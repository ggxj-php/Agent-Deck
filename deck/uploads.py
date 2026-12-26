"""聊天上传的图片：校验 → 归一化 → 落盘 → 历史里留「标记 + 摘要」。

方案 B（对齐大厂做法，规模缩小版）：

1. **现场用**：归一化后的图直接进这一轮的多模态请求 —— 精度最高；
2. **落盘**：写到 `workspace/uploads/<id>.<ext>`，同时记进 `.cache/upload_index.json`；
3. **历史里只留标记**：这一轮跑完，把多模态大块换成
   `[图片 #id uploads/id.jpg：一句话摘要]`，省 token 也留了线索；
4. **最近 1~2 轮自动 rehydrate**：发请求前把最近的图重新塞回多模态，
   模型「看得见」，不用它自己判断要不要看；
5. **更久远的**：只有摘要，需要细节时人格会让它 `read_img uploads/<id>.jpg` 回看原图；
6. **72 小时 TTL**：按文件自己的 mtime 算过期，过期且单个满 20 MiB 的才清掉
   （后台每 5 分钟扫一次），小附件和它们的索引留着；门槛跟 cleanup.sweep 共用，
   不在服务器上无限堆积大文件。

校验仍然只认魔术字节 + 解码重编码（洗 polyglot、剥 EXIF）。

会话隔离（2026-12-23）：普通图片/附件按 sandbox 的 owner+session 落到
`users/<uid>/sessions/<sid>/uploads/`（无会话则 `users/<uid>/standalone/uploads/`）。
网页上传的普通附件先在 `.cache/upload_staging/` 暂存（索引带 `staging: True`），
聊天验证会话归属后由 `bind_file(fid, owner, session_id)` 原子绑定；同用户同会话
重发是幂等的，别的会话/账号或旧记录一律拒绝。

索引 `.cache/upload_index.json` 每条记录的格式：

    {file, owner, session, kind, ts, size, ...}
    - file: 单个文件名；owner: 用户 id；session: 会话 id，或 null 表示 standalone；
      **没有 session 键** 表示尚未核实的旧记录（只能按旧 owner 规则读，不参与绑定）。
    - kind: "file" 或 "image"；普通附件另有 name / ext，图片另有 mime。
    - staging: 仅暂存中的普通附件为 True（无 session 键，所有工具/读取都看不到）。

迁移时：可靠记录把原件复制到对应 session 的 uploads 并补上 `session`（没有
会话归属就不要复制/不要补键）；冲突或无法核实的保持原样、不覆盖任何现有文件。
"""
import base64
import binascii
import contextlib
import json
import os
import re
import secrets
import shutil
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import sandbox
from .cleanup import MIN_SWEEP_BYTES
from .config import PROJECT_ROOT

try:
    import fcntl
except ImportError:                 # Windows
    fcntl = None


_UNSET = object()


def upload_dir(owner=None, *, session_id=_UNSET):
    """当前身份自己的 uploads 目录。

    owner / session_id 不传时取当前线程身份（sandbox 的 owner / session）。
    显式 session_id=None 表示无会话兼容根（standalone）；显式给了别的 owner
    时不会继承线程里另一个 owner 的会话。
    """
    eff_owner, eff_session = _caller(owner, session_id)
    return os.path.join(
        sandbox.user_workspace(eff_owner, session_id=eff_session or ""), "uploads"
    )


INDEX_PATH = os.path.join(PROJECT_ROOT, ".cache", "upload_index.json")
# 网页上传的普通附件先落在这里：它在 workspace 之外，文件工具按相对/绝对路径
# 都够不到；聊天鉴权后由 bind_file 搬进 users/<uid>/sessions/<sid>/uploads。
STAGING_DIR = os.path.join(PROJECT_ROOT, ".cache", "upload_staging")

MAX_BYTES = 4 * 1024 * 1024
MAX_COUNT = 6
MAX_SIDE = 8000
MAX_AFTER_ENCODE = 10 * 1024 * 1024
TTL_SECONDS = 72 * 3600        # 按文件 mtime 保留 72 小时，满 20 MiB 的过期文件才清
SUMMARY_MAX_TOKENS = 500

_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"BM", "bmp"),
)
_DATA_URL = re.compile(r"^data:image/[a-zA-Z0-9.+-]{1,20};base64,(.+)$", re.S)
# 普通附件：不限定 MIME，只要是 data:<mime>;base64,<...>
_ANY_DATA_URL = re.compile(r"^data:[^,]{1,80};base64,(.+)$", re.S)

_INDEX_LOCK = threading.RLock()


def _same_owner(a, b):
    if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
        return False
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _same_session(a, b):
    if a is None or b is None:
        return a is None and b is None
    return str(a) == str(b)


def _caller(owner=None, session_id=_UNSET):
    """归一出调用者的 (owner, session)。

    owner 不传用线程 owner；session 不传用线程 session，但显式指定了别的 owner
    时不会把线程里那一位用户的会话带过去（退回无会话 standalone）。
    """
    thread_owner = sandbox.current_owner()
    eff_owner = thread_owner if owner is None else owner
    if session_id is not _UNSET:
        eff_session = session_id
    elif owner is None or _same_owner(owner, thread_owner):
        eff_session = sandbox.current_session()
    else:
        eff_session = None
    return eff_owner, eff_session


def _staging_dir():
    if os.path.islink(STAGING_DIR):
        raise ValueError("上传暂存目录是链接，拒绝使用")
    os.makedirs(STAGING_DIR, exist_ok=True)
    if os.path.islink(STAGING_DIR):
        raise ValueError("上传暂存目录是链接，拒绝使用")
    return STAGING_DIR


def _record_upload_dir(item):
    """索引记录对应的物理目录：暂存 / 已绑定会话 / 旧无会话兼容根。"""
    if item.get("staging") is True:
        return _staging_dir()
    if "session" in item:
        return upload_dir(item.get("owner"), session_id=item.get("session"))
    # 旧图片仅供已登录的本人在历史消息中查看，不向任何会话挂载。
    if item.get('owner') is not None:
        return os.path.join(sandbox.user_container(item['owner']), 'uploads')
    return upload_dir(item.get("owner"), session_id=None)


@contextlib.contextmanager
def _index_guard():
    """索引读改写串行化：进程内用 RLock，多进程用索引旁的 flock。"""
    with _INDEX_LOCK:
        os.makedirs(os.path.dirname(INDEX_PATH) or '.', exist_ok=True)
        with open(INDEX_PATH + '.lock', 'a+') as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield


def _visible(item, owner=None, session_id=_UNSET, *, account_wide=False):
    """这条索引记录对当前调用者是否可见。

    - 暂存记录对所有工具/读取入口都不可见；
    - 带 session 字段的记录（含显式 None=standalone）必须 owner 一致，且默认
      还要 session 一致；account_wide 只放开同账号的会话差别；
    - 没有 session 字段的旧记录仅供已登录本人展示，不向工具开放。
    """
    if not isinstance(item, dict):
        return False
    if item.get("staging") is True:
        return False
    eff_owner, eff_session = _caller(owner, session_id)
    if "session" in item:
        if item.get("owner") is None:
            # 无身份的维护脚本/单测留下的无主记录：只有同样无身份才可读
            if eff_owner is not None:
                return False
        elif not _same_owner(item.get("owner"), eff_owner):
            return False
        if account_wide:
            return True
        return _same_session(item.get("session"), eff_session)
    if not eff_session and sandbox.current_owner() is None and not sandbox.current_session():
        return item.get('owner') == eff_owner  # 离线维护查询
    return account_wide and eff_owner is not None and _same_owner(item.get('owner'), eff_owner)


def _file_public(fid, item):
    fname = item.get("file")
    return {
        "id": str(fid),
        "path": f"uploads/{fname}",
        "name": item.get("name") or fname,
        "size": int(item.get("size") or 0),
        "ext": item.get("ext") or "",
    }


# ---------------- 校验 / 归一化 ----------------

def _sniff(data):
    for sig, ext in _SIGNATURES:
        if data.startswith(sig):
            return ext
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return ""


def _decode(data_url):
    m = _DATA_URL.match((data_url or "").strip())
    if not m:
        return None, "不是内联图片格式"
    try:
        data = base64.b64decode(m.group(1).strip(), validate=False)
    except (binascii.Error, ValueError):
        return None, "base64 解不开"
    if not data:
        return None, "内容是空的"
    if len(data) > MAX_BYTES:
        return None, f"超过 {MAX_BYTES // 1048576}MB 上限"
    return data, ""


def _normalize(data):
    """解码 + 重新编码：洗掉附加数据、剥掉 EXIF。返回 (bytes, 扩展名, 错误)。"""
    try:
        import io

        from PIL import Image
    except ImportError:
        ext = _sniff(data)
        return (data, ext, "") if ext else (None, "", "没装 Pillow，没法解码校验")

    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:            # noqa: BLE001
        return None, "", f"解不开（{exc}）"
    if max(img.size) > MAX_SIDE:
        return None, "", f"尺寸太大（{img.size[0]}x{img.size[1]}，上限 {MAX_SIDE}px）"


    has_alpha = img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info)
    buf = io.BytesIO()
    try:
        if has_alpha:
            img.save(buf, "PNG", optimize=True)
            ext = "png"
        else:
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.save(buf, "JPEG", quality=90, optimize=True)
            ext = "jpg"
    except Exception as exc:            # noqa: BLE001
        return None, "", f"重编码失败（{exc}）"

    out = buf.getvalue()
    if len(out) > MAX_AFTER_ENCODE:
        try:
            scale = (MAX_AFTER_ENCODE / len(out)) ** 0.5
            img2 = img.resize((max(1, int(img.size[0] * scale)),
                               max(1, int(img.size[1] * scale))))
            buf = io.BytesIO()
            img2.convert("RGB").save(buf, "JPEG", quality=85, optimize=True)
            out, ext = buf.getvalue(), "jpg"
        except Exception:               # noqa: BLE001
            pass
    return out, ext, ""


# ---------------- 索引 ----------------

def _load_index():
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index(index):
    try:
        os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
        tmp = INDEX_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)
        os.replace(tmp, INDEX_PATH)
        return True
    except OSError:
        return False


def owner_of(aid):
    """这张图是哪个用户传的（没记录返回 None）。"""
    item = _load_index().get(aid or "")
    return (item or {}).get("owner")


def _safe_name(name):
    """索引里的文件名只能是单个文件名：带路径分隔符、.. 或空的一律不认。"""
    name = str(name or "")
    if not name or name != os.path.basename(name) or name in (".", ".."):
        return ""
    return name


def sweep(ttl=TTL_SECONDS):
    """删掉「单个满 20 MiB 且文件自己 mtime 过期」的附件，返回删了几条。

    过期只看文件最后修改时间（mtime），不看上传/索引时间；门槛跟 cleanup.sweep 共用
    MIN_SWEEP_BYTES，所以小附件本身和它的索引都留着，目录也不动。
    索引里有、盘上已经没有的那条顺手清掉（孤儿索引）；只有「文件不存在」才动索引，
    读不动（权限之类）先跳过，免得把还好端端的小文件索引误删。
    文件名不是单个文件名、或用户上传目录本身是符号链接的条目也跳过——不跟链接走。
    目录按记录自己的 owner/session（或暂存区）解析，不依赖后台线程身份。
    """
    with _index_guard():
        return _sweep(ttl)


def purge_session(owner, session_id):
    """删除某个用户某会话的上传索引记录，返回清理条数。

    删除会话工作区前必须调用：否则过期的索引会保留，后续 sweep 解析记录时
    又会通过 user_workspace 把已经删掉的会话目录重新创建出来。
    """
    if owner is None or session_id is None or session_id == "":
        return 0
    with _index_guard():
        index = _load_index()
        doomed = [
            aid for aid, item in index.items()
            if (isinstance(item, dict)
                and item.get("staging") is not True
                and "session" in item
                and _same_owner(item.get("owner"), owner)
                and _same_session(item.get("session"), session_id))
        ]
        if not doomed:
            return 0
        for aid in doomed:
            index.pop(aid, None)
        if not _save_index(index):
            raise OSError("上传索引保存失败")
        return len(doomed)


def _sweep(ttl=TTL_SECONDS):
    now = time.time()
    index = _load_index()
    removed = 0
    for aid, item in list(index.items()):
        if not isinstance(item, dict):
            continue                        # 条目坏了，不碰
        if 'session' not in item and not item.get('staging') and item.get('owner') is not None:
            continue  # 未知归属的历史原件和索引均保留
        fname = _safe_name(item.get("file"))
        if not fname:
            continue
        try:
            udir = _record_upload_dir(item)
        except (ValueError, OSError):
            continue
        if os.path.islink(udir):
            continue
        path = os.path.join(udir, fname)
        try:
            st = os.lstat(path)             # 不跟链接：链接 / 特殊文件都不是普通文件
        except FileNotFoundError:
            index.pop(aid, None)            # 文件没了，索引是孤儿
            removed += 1
            continue
        except OSError:
            continue                        # 读不动：文件可能还在，索引别动
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size < MIN_SWEEP_BYTES:
            continue
        if now - st.st_mtime < ttl:         # 正好 72 小时算到期
            continue
        try:
            os.remove(path)
        except OSError:
            continue                        # 删不动就留着，下次再说
        index.pop(aid, None)
        removed += 1
    # 孤儿文件不全局扫，避免跨用户目录误删
    if removed:
        _save_index(index)
    return removed


# ---------- 通用文件（非图片）上传 ----------
FILE_MAX_BYTES = 20 * 1024 * 1024          # 单文件 20MB
FILE_MAX_COUNT = 6
FILE_EXTS = (".pdf", ".docx", ".doc", ".txt", ".md", ".csv", ".json", ".py",
             ".js", ".ts", ".java", ".c", ".cpp", ".h", ".zip", ".xlsx", ".pptx",
             ".html", ".xml", ".yaml", ".yml", ".log", ".sql",
             # 音频：给视频配背景音乐用（上传后模型会拿 make_public_link 做成直链）
             ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus")

# 声明式：扩展名 -> 读取工具；app.py 只按这张表生成提示，不写具体类型分支。
FILE_READERS = {".pdf": "read_pdf", ".docx": "read_doc", ".doc": "read_doc"}
AUDIO_EXTS = frozenset((".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus"))

_SAFE_NAME = re.compile(r"[^\w.\-\u4e00-\u9fff]+")


def _clean_filename(name):
    """只留文件名本身：去掉目录、控制字符、把危险符号换成 _；截断时保留扩展名。"""
    name = os.path.basename(str(name or "")).strip()
    stem, ext = os.path.splitext(name)
    ext = _SAFE_NAME.sub("", ext)[:12]
    stem = _SAFE_NAME.sub("_", stem).strip("._") or "file"
    keep = max(1, 80 - len(ext))
    return (stem[:keep] + ext) or "file"


def _write_new_file(path, data):
    """新建一个普通文件并写入；不跟随/不覆盖已有路径（含链接）。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o666)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def save_file(name, data_url, owner=None, *, staging=False, session_id=_UNSET):
    """保存一个用户上传的普通文件（base64 data URL）。返回 (info, error)。

    staging=True：先落进工具不可见的暂存区，索引带 ``staging: True``（不绑定
    会话、没有 session 字段）。网页上传走这里，聊天鉴权后再由 bind_file 绑定。
    staging=False：保留旧的直接落盘接口（无会话单测/非 web 调用），按当前身份
    （显式或线程 owner/session，无会话即 standalone）写进 uploads。
    """
    raw_name = str(name or "")
    clean = _clean_filename(raw_name)
    ext = os.path.splitext(clean)[1].lower()
    if ext not in FILE_EXTS:
        print(f"[upload] rejected ext: name={raw_name!r} clean={clean!r} ext={ext!r}", flush=True)
        return None, f"不支持这种文件类型（{ext or '无扩展名'}），能传：{' '.join(FILE_EXTS)}"
    match = _ANY_DATA_URL.match(str(data_url or ""))
    if not match:
        return None, "文件内容不是合法的 data URL"
    try:
        # Android 端可能用带换行的 Base64.DEFAULT；先去空白再严格校验。
        b64 = re.sub(r"\s+", "", match.group(1))
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        print(f"[upload] base64 decode failed: name={clean!r} ext={ext!r}", flush=True)
        return None, "文件内容解码失败"
    if len(data) > FILE_MAX_BYTES:
        return None, f"文件太大（{len(data) // 1024 // 1024}MB，上限 {FILE_MAX_BYTES // 1024 // 1024}MB）"
    if not data:
        return None, "空文件"

    eff_owner, eff_session = _caller(owner, session_id)
    if staging and eff_owner is None:
        return None, "附件暂存需要登录身份"
    with _index_guard():
        _sweep()
        if staging:
            try:
                udir = _staging_dir()
            except (OSError, ValueError):
                return None, "上传暂存目录不可用"
        else:
            udir = upload_dir(owner, session_id=session_id)
        try:
            os.makedirs(udir, exist_ok=True)
        except OSError:
            return None, "上传目录不可用"
        if os.path.islink(udir):
            return None, "上传目录是链接，拒绝写入"
        index = _load_index()
        fid = secrets.token_hex(6)
        stored = f"{fid}{ext}"
        path = os.path.join(udir, stored)
        try:
            _write_new_file(path, data)
        except OSError:
            return None, "文件存不下来"
        if staging:
            index[fid] = {"file": stored, "ts": time.time(), "owner": eff_owner,
                          "kind": "file", "name": clean, "size": len(data),
                          "ext": ext, "staging": True}
        else:
            index[fid] = {"file": stored, "ts": time.time(), "owner": eff_owner,
                          "session": eff_session, "kind": "file", "name": clean,
                          "size": len(data), "ext": ext}
        if not _save_index(index):
            try:
                os.remove(path)
            except OSError:
                pass
            return None, "上传索引写入失败"
    if staging:
        # 保留旧客户端的相对路径字段；绑定前这里没有实际文件。
        return {"id": fid, "path": f"uploads/{stored}", "name": clean, "size": len(data), "ext": ext,
                "staged": True}, ""
    return {"id": fid, "path": f"uploads/{stored}", "name": clean,
            "size": len(data), "ext": ext}, ""


def _copy_new_file(src, dst):
    """把已确认是普通文件的暂存件复制到新文件（不跟链接，写完刷盘）。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(src, flags)
    with os.fdopen(fd, "rb") as fin, open(dst, "xb") as fout:
        shutil.copyfileobj(fin, fout)
        fout.flush()
        os.fsync(fout.fileno())


def bind_file(fid, owner, session_id):
    """把网页暂存的普通附件原子绑定到唯一 (owner, session)。

    只接受索引里 owner 匹配、``staging: True`` 的暂存记录；旧记录（没有 staging
    标记，或没有 session 的未知记录）不会在这里被迁移。绑定成功返回与 file_info
    相同形状的 dict（含 ``uploads/<文件>`` 相对路径）。失败返回 None，不产生标记/
    指令。同用户、同会话重复发送同一个 id 是幂等的；别的用户或别的会话一律 None。
    """
    fid = str(fid or "")
    if not fid or owner is None:
        return None
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        with _index_guard():
            index = _load_index()
            item = index.get(fid)
            if not isinstance(item, dict) or item.get("kind") != "file":
                return None
            if item.get("owner") is None or not _same_owner(item.get("owner"), owner):
                return None
            if item.get("staging") is not True:
                # 已绑定：只允许同一会话重复发送时继续使用；旧记录不触发迁移
                if "session" in item and _same_session(item.get("session"), session_id):
                    return _file_public(fid, item)
                return None
            fname = _safe_name(item.get("file"))
            if not fname:
                return None
            src = os.path.join(_staging_dir(), fname)
            try:
                src_stat = os.lstat(src)
            except OSError:
                return None
            if not stat.S_ISREG(src_stat.st_mode):
                return None
            try:
                target_root = sandbox.user_workspace(owner, session_id=session_id)
            except (ValueError, OSError):
                return None
            target_dir = os.path.join(target_root, "uploads")
            try:
                os.makedirs(target_dir, exist_ok=True)
            except OSError:
                return None
            if os.path.islink(target_dir):
                return None
            dst = os.path.join(target_dir, fname)
            tmp = dst + "." + secrets.token_hex(4) + ".part"
            try:
                _copy_new_file(src, tmp)
                os.link(tmp, dst)  # 原子发布且绝不覆盖现有文件
            except OSError:
                return None
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            updated = dict(item)
            updated["session"] = session_id
            updated["staging"] = False
            updated["bound_ts"] = time.time()
            index[fid] = updated
            if not _save_index(index):
                try:
                    os.remove(dst)
                except OSError:
                    pass
                return None
            try:
                os.remove(src)
            except OSError:
                pass
            return _file_public(fid, updated)
    except (ValueError, OSError):
        return None


def file_info(fid, owner=None, *, session_id=_UNSET, account_wide=False):
    """按 id 取已上传文件的信息（文件名 / 路径 / 大小），给别人拼标记用。

    暂存中的文件不可见；带 session 的记录默认必须会话一致，显式
    ``account_wide=True`` 才只按同账号校验（服务端已鉴权的展示入口）。
    """
    item = _load_index().get(str(fid or ""))
    if not item or item.get("kind") != "file":
        return None
    if not _safe_name(item.get("file")):
        return None
    if not _visible(item, owner, session_id, account_wide=account_wide):
        return None
    return _file_public(fid, item)


# ---------------- 存 / 取 ----------------

def save(data_urls, owner=None, *, session_id=_UNSET):
    """校验并落盘。返回 (refs, notes)。

    refs 里每项：{"id", "path"（相对 workspace）, "mime"}
    默认按线程上下文（owner + session）落盘；显式给了 session_id 时以它为准。
    """
    urls = [u for u in (data_urls or []) if isinstance(u, str) and u.strip()]
    if not urls:
        return [], []
    if len(urls) > MAX_COUNT:
        urls = urls[:MAX_COUNT]

    eff_owner, eff_session = _caller(owner, session_id)
    with _index_guard():
        _sweep()
        udir = upload_dir(owner, session_id=session_id)
        refs, notes = [], []
        try:
            os.makedirs(udir, exist_ok=True)
        except OSError as exc:
            return [], [f"上传目录不可用：{exc}"]
        if os.path.islink(udir):
            return [], ["上传目录是链接，拒绝写入"]
        index = _load_index()

        for number, url in enumerate(urls, 1):
            data, why = _decode(url)
            if data is None:
                notes.append(f"第 {number} 张被拒：{why}")
                continue
            if not _sniff(data):
                notes.append(f"第 {number} 张被拒：不是真图片（魔术字节对不上）")
                continue
            clean, ext, why = _normalize(data)
            if clean is None:
                notes.append(f"第 {number} 张被拒：{why}")
                continue

            aid = secrets.token_hex(6)
            fname = aid + "." + ext
            full = os.path.join(udir, fname)
            try:
                _write_new_file(full, clean)
            except OSError as exc:
                notes.append(f"第 {number} 张存不下来：{exc}")
                continue

            index[aid] = {"file": fname, "ts": time.time(), "size": len(clean),
                          "mime": "image/png" if ext == "png" else "image/jpeg",
                          "owner": eff_owner, "session": eff_session,
                          "kind": "image"}
            refs.append({"id": aid, "path": "uploads/" + fname,
                         "mime": index[aid]["mime"]})
        if refs and not _save_index(index):
            for ref in refs:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(udir, index[ref['id']]['file']))
            return [], notes + ['图片索引写入失败，请重新上传']
    return refs, notes


def data_url(aid, owner=None, *, session_id=_UNSET, account_wide=False):
    """按 id 把图读回来，转成 data URL（rehydrate 用）。

    默认按线程（或显式）owner+session 限制，不匹配返回空串；只有显式
    ``account_wide=True`` 才放宽到同账号（已鉴权的网页历史展示用）。
    """
    item = _load_index().get(aid)
    if not _visible(item, owner, session_id, account_wide=account_wide):
        return ""
    if (account_wide or item.get('owner') is not None) and (
        item.get('kind') == 'file' or not str(item.get('mime', '')).startswith('image/')
    ):
        return ''
    fname = _safe_name(item.get("file"))
    if not fname:
        return ""
    try:
        udir = _record_upload_dir(item)
    except OSError:
        return ""
    except ValueError:
        return ""
    if os.path.islink(udir):
        return ""
    path = os.path.join(udir, fname)
    try:
        st = os.lstat(path)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    if not raw:
        return ""
    return "data:" + (item.get("mime") or "image/jpeg") + ";base64," + \
        base64.b64encode(raw).decode("ascii")


# ---------------- 摘要 ----------------

def summarize(refs, owner=None, *, session_id=_UNSET):
    """给这一批图各写一句 60 字以内的摘要（每张一个视觉调用，最多 3 路并行）。

    拿不到就跳过那张，标记里只留路径，不影响主流程。
    线程池 worker 不继承线程身份，这里在进入前归一身份并在每个 worker 里补上。
    """
    if not refs:
        return {}
    eff_owner, eff_session = _caller(owner, session_id)
    try:
        from . import llm, settings
    except Exception:              # noqa: BLE001
        return {}

    prompt = ("请用中文给这张图写一句 60 字以内的摘要，只写图里实际出现的内容；"
              "不要写“未涉及/没有出现/无关”这类否定说明，也不要列出图中不存在的类型。"
              "如果图中确实出现 BCE / B-C-E / 边界类 / 控制类 / 实体类 / 时序图 / "
              "分析类 / 架构图 / 用例图 / VOPC / 鲁棒图 这些任务类型词，才原样保留。"
              "只输出这一句摘要，不要序号、不要客套。")

    def _one(ref):
        prev_owner = sandbox.current_owner()
        prev_session = sandbox.current_session()
        sandbox.set_owner(eff_owner)
        sandbox.set_session(eff_session)
        try:
            url = data_url(ref["id"])
        finally:
            sandbox.set_owner(prev_owner)
            sandbox.set_session(prev_session)
        if not url:
            return ""
        try:
            text = llm.complete(
                [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": url}},
                ]}],
                model=settings.vision_model(),
                api_key=settings.key_for(vision=True),
                base_url=settings.base_url_for(vision=True),
                max_tokens=SUMMARY_MAX_TOKENS,
                thinking=False,
            )
            line = (text or "").strip().split("\n")[0].strip()
            return re.sub(r"^\d+[.、)）]\s*", "", line)[:80]
        except Exception:          # noqa: BLE001
            return ""

    with ThreadPoolExecutor(max_workers=min(3, len(refs))) as pool:
        lines = list(pool.map(_one, refs))
    return {ref["id"]: line for ref, line in zip(refs, lines) if line}


def marker_text(refs, summaries=None, notes=None):
    """拼进历史的那段标记文本。"""
    summaries = summaries or {}
    lines = []
    for ref in refs or []:
        summary = summaries.get(ref["id"]) or "（没生成摘要）"
        summary = ' '.join(summary.splitlines()).replace('[', '［').replace(']', '］')
        lines.append(f"[图片 #{ref['id']} {ref['path']}：{summary}]")
    if notes:
        lines.append("（有图片没能收下：" + "；".join(notes) + "）")
    return "\n".join(lines)
