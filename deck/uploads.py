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
"""
import base64
import binascii
import json
import os
import re
import secrets
import stat
import time
from concurrent.futures import ThreadPoolExecutor

from . import sandbox
from .cleanup import MIN_SWEEP_BYTES
from .config import PROJECT_ROOT


def upload_dir(owner=None):
    """每个用户自己的 uploads 目录；owner 不传时取当前工具上下文。"""
    return os.path.join(sandbox.user_workspace(owner), "uploads")
INDEX_PATH = os.path.join(PROJECT_ROOT, ".cache", "upload_index.json")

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
    except OSError:
        pass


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
    """
    now = time.time()
    index = _load_index()
    removed = 0
    for aid, item in list(index.items()):
        if not isinstance(item, dict):
            continue                        # 条目坏了，不碰
        fname = _safe_name(item.get("file"))
        udir = upload_dir(item.get("owner"))
        if not fname or os.path.islink(udir):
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


def save_file(name, data_url, owner=None):
    """保存一个用户上传的普通文件（base64 data URL）。返回 (info, error)。"""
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

    sweep()
    udir = upload_dir(owner)
    os.makedirs(udir, exist_ok=True)
    index = _load_index()
    fid = secrets.token_hex(6)
    stored = f"{fid}{ext}"
    path = os.path.join(udir, stored)
    with open(path, "wb") as fp:
        fp.write(data)
    index[fid] = {"file": stored, "ts": time.time(), "owner": owner,
                  "kind": "file", "name": clean, "size": len(data), "ext": ext}
    _save_index(index)
    return {"id": fid, "path": f"uploads/{stored}", "name": clean,
            "size": len(data), "ext": ext}, ""


def file_info(fid, owner=None):
    """按 id 取已上传文件的信息（文件名 / 路径 / 大小），给别人拼标记用。"""
    item = _load_index().get(str(fid or ""))
    if not item or item.get("kind") != "file":
        return None
    if owner is not None and item.get("owner") is not None and int(item["owner"]) != int(owner):
        return None
    return {"id": str(fid), "path": f"uploads/{item.get('file')}",
            "name": item.get("name") or item.get("file"),
            "size": int(item.get("size") or 0), "ext": item.get("ext") or ""}


# ---------------- 存 / 取 ----------------

def save(data_urls, owner=None):
    """校验并落盘。返回 (refs, notes)。

    refs 里每项：{"id", "path"（相对 workspace）, "mime"}
    """
    urls = [u for u in (data_urls or []) if isinstance(u, str) and u.strip()]
    if not urls:
        return [], []
    if len(urls) > MAX_COUNT:
        urls = urls[:MAX_COUNT]

    sweep()
    udir = upload_dir(owner)
    os.makedirs(udir, exist_ok=True)
    index = _load_index()
    refs, notes = [], []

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
            with open(full, "wb") as fh:
                fh.write(clean)
        except OSError as exc:
            notes.append(f"第 {number} 张存不下来：{exc}")
            continue

        index[aid] = {"file": fname, "ts": time.time(), "size": len(clean),
                      "mime": "image/png" if ext == "png" else "image/jpeg",
                      "owner": owner}
        refs.append({"id": aid, "path": "uploads/" + fname,
                     "mime": index[aid]["mime"]})
    _save_index(index)
    return refs, notes


def data_url(aid, owner=None):
    """按 id 把图读回来，转成 data URL（rehydrate 用）。owner 不匹配返回空串。"""
    item = _load_index().get(aid)
    if not item:
        return ""
    if owner is not None and item.get("owner") is not None and int(item["owner"]) != int(owner):
        return ""
    path = os.path.join(upload_dir(item.get("owner")), item.get("file") or "")
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    if not raw:
        return ""
    return "data:" + (item.get("mime") or "image/jpeg") + ";base64," + \
        base64.b64encode(raw).decode("ascii")


# ---------------- 摘要 ----------------

def summarize(refs):
    """给这一批图各写一句 60 字以内的摘要（每张一个视觉调用，最多 3 路并行）。

    拿不到就跳过那张，标记里只留路径，不影响主流程。
    """
    if not refs:
        return {}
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
        url = data_url(ref["id"])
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
        lines.append(f"[图片 #{ref['id']} {ref['path']}：{summary}]")
    if notes:
        lines.append("（有图片没能收下：" + "；".join(notes) + "）")
    return "\n".join(lines)
