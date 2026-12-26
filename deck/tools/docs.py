"""文档工具：读工作区里的 PDF / Word / 图片。

PDF 和 Word 里的**文字**直接抽出来；抽不出文字的图（扫描页、插图、照片）可以
顺手丢给视觉模型看一眼，返回图片描述——走的是和聊天里直接发图**同一条多模态链路**
（`settings.vision_model()` + `key_for(vision=True)` + `base_url_for(vision=True)`），
所以后台配的图片模型 / key / 接口地址一变，这里也跟着变。

看图按张计费，所以默认每次最多描述 3 张；额度用完只报还剩几张，不再调用。
"""
import base64
import hashlib
import io
import json
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from .. import image_safe, llm, settings
from ..sandbox import safe_path

MAX_OUTPUT_CHARS = 20000          # 一次返回给模型的文字上限
MAX_IMAGE_BYTES = 4 * 1024 * 1024  # 和聊天发图的上限保持一致
DEFAULT_MAX_IMAGES = 3             # 单次最多描述几张图
HARD_MAX_IMAGES = 10
DEFAULT_PAGE_CAP = 12              # 不给 pages 时最多读多少页
VISION_MAX_TOKENS = int(os.environ.get("VISION_MAX_TOKENS", "3000"))
VISION_PARALLEL = max(1, int(os.environ.get("VISION_PARALLEL", "3")))
VISION_MAX_SIDE = int(os.environ.get("VISION_MAX_SIDE", "3000"))
VISION_JPEG_QUALITY = int(os.environ.get("VISION_JPEG_QUALITY", "92"))
VISION_MIN_WIDTH = int(os.environ.get("VISION_MIN_WIDTH", "900"))
VISION_TILE_HEIGHT = int(os.environ.get("VISION_TILE_HEIGHT", "1500"))
VISION_TILE_OVERLAP = int(os.environ.get("VISION_TILE_OVERLAP", "300"))
VISION_UPSCALE_MAX = float(os.environ.get("VISION_UPSCALE_MAX", "4.0"))

# 同一张图 + 同一个 prompt 的视觉结果缓存。模型在长会话里很容易重复 read_img，
# 每次都要重新走视觉模型（慢、按张计费）；缓存后重复调用直接返回。
_IMG_CACHE = OrderedDict()
_IMG_CACHE_LOCK = Lock()
_IMG_CACHE_MAX = 64

# 多模态主模型直通模式：只把压缩后的图片挂在内存里，工具回执给一个 id，
# core 再把图片作为 image_url 附加到下一轮上下文。不调用视觉模型。
_DIRECT_IMAGES = OrderedDict()
_DIRECT_IMAGES_LOCK = Lock()
_DIRECT_IMAGES_MAX = 32

TRANSCRIBE_INSTRUCTION = (
    "完整、逐字转录图片里所有可见内容：题目、选项、填空、手写答案、公式、符号、"
    "表格每一行每一列、图表标题和坐标轴，保持原有顺序和题号。"
    "不要摘要、不要省略、不要只写要点、不要客套；看不清的字用「□」标出。"
    "数学公式里的上下标、分位数、自由度必须逐字保留：例如 χ²_{0.975}(21) 不能写成 χ²_{0.05}(21)，"
    "t_{0.2}(6) 不能写成 t_{0.1}(6)，χ²_{0.01}(42) 不能漏掉 42；看不清就列入下面的位置。"
    "如果任何字、公式、表格或手写答案看不清，不要猜：在转录末尾单独写「看不清的位置：」，"
    "写清题号、第几行/第几列/哪个字段、大致在图片的哪个区域，并明确建议用户重拍该位置。"
    "如果图片几乎没有文字，再详细描述画面和图表内容。"
)
DEFAULT_IMAGE_PROMPT = TRANSCRIBE_INSTRUCTION


def _sniff_mime(data):
    """靠魔数认图片格式，别信扩展名。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return ""


def _prepare_image(data):
    """压缩一下再送模型：长边超 1600 就缩小，统一转 JPEG。

    文档里抽出来的图经常是几 MB 的位图，直接发又慢又容易撞上 4MB 上限；
    缩到 1600 长边对「看图说话」完全够用，顺便省 token。
    没装 Pillow 或者压不了就原样返回，不影响主流程。
    """
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if max(img.size) > VISION_MAX_SIDE:
            img.thumbnail((VISION_MAX_SIDE, VISION_MAX_SIDE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=VISION_JPEG_QUALITY)
        out = buf.getvalue()
        return out if len(out) < len(data) else data
    except Exception:                              # noqa: BLE001
        return data


def _vision_tiles(data):
    """把窄/长截图变成适合视觉模型的图块。

    手机长截图常见 300px 宽、1500px 高，直接送模型字太小；先按宽度放大，
    再按纵向切块（带重叠），每块单独转录。普通图片原样返回，不额外调用。
    返回 [(段标签, JPEG bytes), ...]。
    """
    try:
        from PIL import Image, ImageFilter, ImageOps

        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        # 窄图先放大；放大后再切，避免一块里字太小
        if img.width < VISION_MIN_WIDTH:
            scale = min(VISION_UPSCALE_MAX, VISION_MIN_WIDTH / max(1, img.width))
            if scale > 1:
                img = img.resize((max(1, int(img.width * scale)),
                                  max(1, int(img.height * scale))), Image.LANCZOS)
                img = img.filter(ImageFilter.UnsharpMask(radius=1.1, percent=80, threshold=2))
        if img.width > VISION_MAX_SIDE:
            img.thumbnail((VISION_MAX_SIDE, VISION_MAX_SIDE))
        if img.height <= VISION_TILE_HEIGHT:
            tiles = [("", img)]
        else:
            step = max(1, VISION_TILE_HEIGHT - VISION_TILE_OVERLAP)
            tiles = []
            top = 0
            while top < img.height:
                bottom = min(img.height, top + VISION_TILE_HEIGHT)
                tiles.append((f"第{len(tiles) + 1}段", img.crop((0, top, img.width, bottom))))
                if bottom >= img.height:
                    break
                top += step
        out = []
        for label, tile in tiles:
            buf = io.BytesIO()
            tile.save(buf, "JPEG", quality=VISION_JPEG_QUALITY)
            out.append((label, buf.getvalue()))
        return out
    except Exception:  # noqa: BLE001
        return [("", data)]


def _describe_image(data, prompt=""):
    """把一张图丢给视觉模型，返回 (描述, 错误)。"""
    if not data:
        return None, "图片数据是空的"
    data = _prepare_image(data)
    mime = _sniff_mime(data)
    if not mime:
        return None, "格式认不出来（不是常见图片）"
    if len(data) > MAX_IMAGE_BYTES:
        return None, f"{len(data)} 字节，超过 {MAX_IMAGE_BYTES} 上限（和聊天发图一致）"
    extra = (prompt or "").strip()
    ask = TRANSCRIBE_INSTRUCTION
    if extra:
        ask += "\n\n用户额外关注：" + extra + "（仍然要先把整张图完整转录，不要只回答这一点）"
    key = hashlib.sha256(data).hexdigest() + "|" + ask
    with _IMG_CACHE_LOCK:
        cached = _IMG_CACHE.get(key)
        if cached:
            _IMG_CACHE.move_to_end(key)
            return cached, ""
    url = "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")

    def _ask(image_url):
        return llm.complete(
            [{
                "role": "user",
                "content": [
                    {"type": "text", "text": ask},
                    {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}},
                ],
            }],
            model=settings.vision_model(),
            api_key=settings.key_for(vision=True),
            base_url=settings.base_url_for(vision=True),
            max_tokens=VISION_MAX_TOKENS,
            thinking=False,
        )

    try:
        text = _ask(url)
    except Exception as exc:                       # noqa: BLE001
        if image_safe.looks_like_image_filter(str(exc)):
            safe = image_safe.sanitize_data_url(url)
            if safe:
                try:
                    text = _ask(safe)
                except Exception as exc2:          # noqa: BLE001
                    return None, f"视觉模型调用失败：{exc2}"
            else:
                return None, f"视觉模型调用失败：{exc}"
        else:
            return None, f"视觉模型调用失败：{exc}"
    text = (text or "").strip()
    if text:
        with _IMG_CACHE_LOCK:
            _IMG_CACHE[key] = text
            _IMG_CACHE.move_to_end(key)
            while len(_IMG_CACHE) > _IMG_CACHE_MAX:
                _IMG_CACHE.popitem(last=False)
    if not text:
        return None, "视觉模型没返回内容"
    return text, None


def _parse_pages(spec, total):
    """解析 pages 参数：""、"3"、"1-5"、"1,4,7"、"2-4,9"。"""
    if not total:
        return []
    spec = (spec or "").strip()
    if not spec:
        return list(range(1, min(total, DEFAULT_PAGE_CAP) + 1))
    picked = set()
    for piece in spec.replace("，", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        if "-" in piece:
            lo, _, hi = piece.partition("-")
            try:
                lo = int(lo.strip())
                hi = int(hi.strip())
            except ValueError:
                continue
            for n in range(max(1, lo), min(total, hi) + 1):
                picked.add(n)
        else:
            try:
                n = int(piece)
            except ValueError:
                continue
            if 1 <= n <= total:
                picked.add(n)
    return sorted(picked)


def _cap(text, budget):
    """总字数封顶，超了截断并说明。"""
    if len(text) <= budget:
        return text, budget - len(text)
    keep = text[:budget]
    return keep + f"\n…（内容太长，后面省略了；总长 {len(text)} 字）", 0


_IMAGE_DECODE_ERROR = (
    '读图失败：这份图片无法完整解码，未发送给模型。不要据此判断用户的原文档损坏。'
    '如果图片是你用脚本提取的，先检查并修正自己的提取脚本，不要重复读同一份失败结果。'
    'JPEG 可能内嵌缩略图，不能按第一个 FF D9 截断。请从原文档的正确数据流重新提取，'
    '用图片解码器读取完整主图并调用 load() 验证，另存后再调用 read_img。'
)
_DECODED_SIZES = OrderedDict()


def _decode_feedback(data):
    # 若在开头的 APP 元数据段中就到达 EOF，FF D9 不可能是主图结束标记。
    pos = 2
    if data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
        while pos + 4 <= len(data) and data[pos] == 255 and 224 <= data[pos+1] <= 239:
            length = int.from_bytes(data[pos+2:pos+4], 'big')
            if length < 2:
                break
            if pos + 2 + length >= len(data) and b'\xff\xd8\xff' in data[pos+4:]:
                return ('检测到提取结果在 JPEG 元数据中的内嵌图结束处截断，主图尚未开始。'
                        '优先修正你自己的截取脚本。' + _IMAGE_DECODE_ERROR)
            pos += 2 + length
    return _IMAGE_DECODE_ERROR


def _decoded_size(data):
    # 只缓存摘要与尺寸，不让长会话每次请求都解码同一张图。
    digest = hashlib.sha256(data).digest()
    with _DIRECT_IMAGES_LOCK:
        if digest in _DECODED_SIZES:
            return _DECODED_SIZES[digest]
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.load()  # 只读文件头可能拿到尺寸，但像素流仍然是截断的。
            size = im.size
    except Exception:  # 不同 Pillow 解码插件抛出的异常类型各异，均不能透传原字节。
        return None
    with _DIRECT_IMAGES_LOCK:
        _DECODED_SIZES[digest] = size
        if len(_DECODED_SIZES) > 256:
            _DECODED_SIZES.popitem(last=False)
    return size


def checked_image_messages(messages):
    """只修复发送副本中 read_img 自动附加的旧图片，不修改历史或用户上传。"""
    out = list(messages)
    for index, msg in enumerate(messages):
        parts = msg.get('content')
        if not (msg.get('internal') and msg.get('role') == 'user' and isinstance(parts, list)):
            continue
        if not any(isinstance(p, dict) and str(p.get('text', '')).startswith('[系统自动附加图片]')
                   for p in parts):
            continue
        for i, part in enumerate(parts):
            if not isinstance(part, dict) or part.get('type') != 'image_url':
                continue
            image = part.get('image_url') or {}
            url = str(image.get('url', '')) if isinstance(image, dict) else ''
            if not url.startswith('data:image/'):
                continue
            try:
                data = base64.b64decode(url.partition(',')[2], validate=True)
            except ValueError:
                data = b''
            if data and _decoded_size(data):
                continue
            if out[index] is msg:
                out[index] = {**msg, 'content': list(parts)}
            out[index]['content'][i] = {'type': 'text', 'text': '更正此前的图片已附加回执：' + _decode_feedback(data)}
    return out


def read_image(path: str) -> str:
    """多模态主模型直通：读图、压缩、缓存，返回 image_id，不调用视觉模型。

    这是 DSH `read_image` 的 Python 版：工具本身只负责把图片规范化并挂到
    下一轮上下文，真正“看”由主模型完成。返回 JSON 用 __taffy_image__ 标记，
    由 core 消费；图片本体不塞进工具文本，避免 base64 撑爆上下文。
    """
    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"
    size = os.path.getsize(full)
    if size > MAX_IMAGE_BYTES:
        return f"错误：图片 {size} 字节，超过 {MAX_IMAGE_BYTES} 上限"
    try:
        with open(full, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return f"读不了这个文件：{exc}"
    if not _decoded_size(raw):
        return _decode_feedback(raw)
    data = _prepare_image(raw)
    dimensions = _decoded_size(data)
    if not dimensions:
        return _IMAGE_DECODE_ERROR
    width, height = dimensions
    mime = _sniff_mime(data)
    if not mime:
        return "读图失败：格式认不出来（不是常见图片）"
    if len(data) > MAX_IMAGE_BYTES:
        return f"读图失败：压缩后仍超过 {MAX_IMAGE_BYTES} 字节"
    key = hashlib.sha256(data).hexdigest()
    url = "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")
    with _DIRECT_IMAGES_LOCK:
        _DIRECT_IMAGES[key] = url
        _DIRECT_IMAGES.move_to_end(key)
        while len(_DIRECT_IMAGES) > _DIRECT_IMAGES_MAX:
            _DIRECT_IMAGES.popitem(last=False)
    return json.dumps({
        "__taffy_image__": True,
        "image_id": key,
        "path": path,
        "media_type": mime,
        "bytes": len(data),
        "width": width,
        "height": height,
    }, ensure_ascii=False)


def consume_image_result(result):
    """从 read_img 的工具回执里取出直通图片。

    返回 (path, data_url, width, height) 或 None。兼容 UNTRUSTED_TOOLS 包在
    外面的「外部内容」边界，避免 JSON 被边界文字包住后解析失败。
    """
    text = str(result or "")
    if "__taffy_image__" not in text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        payload = json.loads(text[start:end + 1])
    except Exception:  # noqa: BLE001
        return None
    if not payload.get("__taffy_image__"):
        return None
    key = str(payload.get("image_id") or "")
    with _DIRECT_IMAGES_LOCK:
        url = _DIRECT_IMAGES.get(key)
        if url:
            _DIRECT_IMAGES.move_to_end(key)
    if not url:
        return None
    return (str(payload.get("path") or ""), url,
            int(payload.get("width") or 0), int(payload.get("height") or 0))


def read_img(path: str, prompt: str = "") -> str:
    """读工作区里的一张图片。

    主模型支持图片输入时直接走 read_image（挂图给主模型，不调视觉模型）；
    否则退回原来的高分辨率视觉转录。
    """
    if settings.chat_supports_image():
        return read_image(path)
    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"
    size = os.path.getsize(full)
    if size > MAX_IMAGE_BYTES:
        return f"错误：图片 {size} 字节，超过 {MAX_IMAGE_BYTES} 上限（和聊天发图一致，先压小一点）"
    try:
        with open(full, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        return f"读不了这个文件：{exc}"
    if not _decoded_size(data):
        return _decode_feedback(data)
    tiles = _vision_tiles(data)
    if len(tiles) == 1:
        desc, err = _describe_image(tiles[0][1], prompt)
        if err:
            return f"读图失败：{err}"
        return f"【{path}】\n{desc}"
    def _one(item):
        i, (label, tile) = item
        tile_prompt = ((prompt or "").strip() + "\n\n" if (prompt or "").strip() else "")
        tile_prompt += (f"这是同一张长截图从上到下的第 {i}/{len(tiles)} 段。"
                        "只完整转录本段可见内容，不要补全其他段、不要摘要；保留题号、选项和公式。"
                        "相邻段有重叠；如果本段边缘的题目被截断，不要据此判定原图看不清，交给相邻段。")
        desc, err = _describe_image(tile, tile_prompt)
        if err:
            return f"【{label}】读取失败：{err}"
        return f"【{label}】\n{desc}"

    with ThreadPoolExecutor(max_workers=min(VISION_PARALLEL, len(tiles))) as pool:
        pieces = list(pool.map(_one, list(enumerate(tiles, 1))))
    return f"【{path}】（长图已分 {len(tiles)} 段识别）\n\n" + "\n\n".join(pieces)


def read_pdf(path: str, pages: str = "", with_images: bool = True,
             max_images: int = DEFAULT_MAX_IMAGES) -> str:
    """读工作区里的 PDF：按页抽文字，抽不出字的图可以交给视觉模型看。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        return "错误：这台机器没装 pypdf，读不了 PDF"

    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"
    try:
        reader = PdfReader(full)
        total = len(reader.pages)
    except Exception as exc:                       # noqa: BLE001
        return f"打不开这个 PDF（{path}）：{exc}"
    if not total:
        return f"这个 PDF 一页都没有：{path}"

    wanted = _parse_pages(pages, total)
    if not wanted:
        return f"pages 参数没解析出有效页码（这个 PDF 共 {total} 页）"

    lines = [f"《{path}》共 {total} 页，本次读第 {wanted[0]}~{wanted[-1]} 页（{len(wanted)} 页）"
             "；内嵌图不再自动送视觉模型，下面给图片占位符。"]

    # 图片序号按整份文档的全局顺序编号，保证 extract_images(images="n") 对得上。
    # 页码可以不连续：跳过某页时也要累计该页的图片数，不能只看第一页之前。
    image_no = 0
    wanted_set = set(wanted)
    for number in range(1, wanted[-1] + 1):
        page = reader.pages[number - 1]
        try:
            images = list(page.images)
        except Exception:                          # noqa: BLE001
            images = []
        if number not in wanted_set:
            image_no += len(images)
            continue
        try:
            text = (page.extract_text() or "").strip()
        except Exception:                          # noqa: BLE001
            text = ""

        lines.append(f"\n--- 第 {number} 页 ---")
        if text:
            lines.append(text)
        elif images:
            lines.append(f"（这一页没有文字层，是图片 / 扫描页，共 {len(images)} 张图）")
        else:
            lines.append("（这一页既没有文字也没有图）")

        for img in images:
            image_no += 1
            lines.append(
                f"[图片 #{image_no}｜第 {number} 页] 用 extract_images(path=\"{path}\", "
                f"images=\"{image_no}\") 提取，再用 read_img 查看原图。"
            )

    return _cap("\n".join(lines), MAX_OUTPUT_CHARS)[0]


def read_doc(path: str, with_images: bool = True,
             max_images: int = DEFAULT_MAX_IMAGES) -> str:
    """读工作区里的 Word（.docx）：段落 + 表格 + 内嵌图。"""
    try:
        import docx
    except ImportError:
        return "错误：这台机器没装 python-docx，读不了 Word"

    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"
    try:
        document = docx.Document(full)
    except Exception as exc:                       # noqa: BLE001
        return f"打不开这个 Word（{path}）：{exc}（老式 .doc 不支持，先另存成 .docx）"

    parts = []
    for para in document.paragraphs:
        text = (para.text or "").strip()
        if text:
            parts.append(text)
    for table in document.tables:
        for row in table.rows:
            parts.append("\t".join((cell.text or "").strip() for cell in row.cells))
    body = "\n".join(parts).strip()

    blobs = []
    try:
        for related in document.part.related_parts.values():
            ctype = getattr(related, "content_type", "") or ""
            if not ctype.startswith("image/"):
                continue
            try:
                blobs.append(related.blob)
            except Exception:                      # noqa: BLE001
                continue
    except Exception:                              # noqa: BLE001
        blobs = []

    lines = [f"《{path}》：正文 {len(body)} 字，内嵌图 {len(blobs)} 张"]
    lines.append("\n--- 正文 ---")
    lines.append(body or "（没有文字内容）")

    if blobs:
        lines.append("\n--- 内嵌图（不自动送视觉模型）---")
        for idx in range(1, len(blobs) + 1):
            lines.append(
                f"[图片 #{idx}] 用 extract_images(path=\"{path}\", images=\"{idx}\") "
                "提取，再用 read_img 查看原图。"
            )
    return _cap("\n".join(lines), MAX_OUTPUT_CHARS)[0]


def _parse_number_spec(spec, total):
    """解析 all / 3 / 3-5 / 3,5 这类 1-based 序号范围。"""
    raw = str(spec or "all").strip().lower()
    if raw in ("", "all", "*"):
        return list(range(1, total + 1))
    picked = set()
    for piece in raw.replace("，", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        if "-" in piece:
            a, b = piece.split("-", 1)
            try:
                start, end = int(a), int(b)
            except ValueError:
                raise ValueError(f"图片范围不是数字：{piece}")
            if start > end:
                start, end = end, start
            picked.update(range(max(1, start), min(total, end) + 1))
        else:
            try:
                n = int(piece)
            except ValueError:
                raise ValueError(f"图片序号不是数字：{piece}")
            if 1 <= n <= total:
                picked.add(n)
    return sorted(picked)


def _image_ext(name="", content_type=""):
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return ext
    return {
        "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
        "image/webp": ".webp", "image/bmp": ".bmp",
    }.get(str(content_type or "").lower(), ".png")


def extract_images(path: str, images: str = "all", pages: str = "all",
                   out_dir: str = "extracted_images") -> str:
    """提取 PDF / DOCX 内嵌图片到 workspace，返回路径，供 read_img 直通查看。

    images: all / 3 / 3-5 / 3,5（1-based，按整份文档顺序）
    pages:  仅 PDF 有效，all / 3 / 3-5；docx 无稳定页码，指定 pages 会报错
    """
    full = safe_path(path)
    if not os.path.isfile(full):
        return f"错误：文件不存在 {path}"
    ext = os.path.splitext(full)[1].lower()
    # out_dir 是模型可控的写目标：走写路径校验，不能落进共享技能目录 / 别人工作区。
    out_full = safe_path(out_dir, write=True)
    os.makedirs(out_full, exist_ok=True)
    entries = []
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            return "错误：这台机器没装 pypdf，提取不了 PDF 图片"
        try:
            reader = PdfReader(full)
            total_pages = len(reader.pages)
        except Exception as exc:  # noqa: BLE001
            return f"打不开这个 PDF（{path}）：{exc}"
        page_wanted = set(_parse_pages(pages, total_pages)) if pages not in ("", "all", "*") else None
        idx = 0
        for page_no, page in enumerate(reader.pages, 1):
            try:
                imgs = list(page.images)
            except Exception:  # noqa: BLE001
                continue
            for img in imgs:
                idx += 1
                # 图片编号始终按整份文档累计；pages 只是筛选输出，不能重置编号。
                if page_wanted is not None and page_no not in page_wanted:
                    continue
                try:
                    data = img.data
                except Exception:  # noqa: BLE001
                    continue
                suffix = _image_ext(getattr(img, "name", ""))
                entries.append({"index": idx, "page": page_no, "data": data,
                                "name": f"pdf_p{page_no}_img{idx}{suffix}"})
    elif ext == ".docx":
        if pages not in ("", "all", "*"):
            return "错误：DOCX 没有稳定页码，pages 只对 PDF 有效"
        try:
            import docx
        except ImportError:
            return "错误：这台机器没装 python-docx，提取不了 Word 图片"
        try:
            document = docx.Document(full)
        except Exception as exc:  # noqa: BLE001
            return f"打不开这个 Word（{path}）：{exc}"
        idx = 0
        try:
            for related in document.part.related_parts.values():
                ctype = getattr(related, "content_type", "") or ""
                if not ctype.startswith("image/"):
                    continue
                idx += 1
                try:
                    data = related.blob
                except Exception:  # noqa: BLE001
                    continue
                suffix = _image_ext("", ctype)
                entries.append({"index": idx, "page": None, "data": data,
                                "name": f"doc_img{idx}{suffix}"})
        except Exception:  # noqa: BLE001
            pass
    else:
        return f"错误：extract_images 只支持 .pdf / .docx，收到 {ext or '无扩展名'}"

    if not idx:
        return f"《{path}》里没有可提取的内嵌图片"
    # 图片序号是整份文档的全局编号；pages 过滤后的 entries 数量不能拿来截断范围。
    wanted = set(_parse_number_spec(images, idx))
    selected = [e for e in entries if e["index"] in wanted]
    if not selected:
        return f"没有匹配的图片（共 {idx} 张，images={images}）"
    lines = [f"《{path}》共 {len(entries)} 张内嵌图，提取 {len(selected)} 张："]
    for e in selected:
        target = os.path.join(out_full, e["name"])
        with open(target, "wb") as fh:
            fh.write(e["data"])
        rel = os.path.relpath(target, safe_path("."))
        lines.append(f"图片 #{e['index']}｜第 {e['page']} 页｜{rel}")
    lines.append("下一步：对需要的路径调用 read_img(path)，主模型会直接看原图。")
    return "\n".join(lines)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "read_pdf",
            "description": (
                "读取工作区 workspace 里的 PDF，按页抽取文字（带页码）。"
                "内嵌图不再自动送视觉模型：返回图片占位符和全局图片序号，"
                "需要看原图时用 extract_images 提取，再 read_img。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对 workspace 的文件路径，例如 books/foo.pdf",
                    },
                    "pages": {
                        "type": "string",
                        "description": (
                            "要读哪些页，支持 \"3\"、\"1-5\"、\"1,4,7\"；"
                            "不填就默认读前 12 页"
                        ),
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_doc",
            "description": (
                "读取工作区 workspace 里的 Word 文档（.docx），抽取段落和表格；"
                "内嵌图只返回占位符和序号，用 extract_images 提取后再 read_img 看原图。"
                "老式 .doc 不支持，得先另存成 .docx。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对 workspace 的文件路径，例如 reports/周报.docx",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_images",
            "description": "从 PDF / DOCX 提取内嵌图片到 workspace，返回路径。"
                           "支持图片序号 all / 3 / 3-5 / 3,5；PDF 还支持 pages 页码范围。"
                           "提取后对路径调用 read_img 让主模型看原图。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区里的 .pdf / .docx 路径"},
                    "images": {"type": "string",
                                "description": "图片序号：all（默认）/ 3 / 3-5 / 3,5，按整份文档顺序"},
                    "pages": {"type": "string",
                              "description": "仅 PDF：页码 all / 3 / 3-5；DOCX 不支持"},
                    "out_dir": {"type": "string",
                                 "description": "输出目录，默认 extracted_images"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_img",
            "description": (
                "读取工作区里的一张图片。主模型支持图片输入时直接把原图挂到上下文，"
                "由主模型自己看；不支持时才走视觉逐字转录。"
                "支持 png/jpg/gif/webp/bmp，单张不超过 4MB；同一张图会复用缓存，"
                "不要为了同一个目的反复读同一张图。自行提取 JPEG 时勿按首个 FF D9 截断，"
                "它可能只是缩略图结尾；提取结果无法解码时先修正自己的脚本并重新提取。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对 workspace 的图片路径，例如 samples/chart.png",
                    },
                },
                "required": ["path"],
            },
        },
    },
]
