"""图片审核误判时的降级：转灰度 + 二值化，去掉颜色/阴影干扰，保留文字。

只在原图被上游图片审核拦截时使用，不改变正常图片。
"""
import base64
import io
import re

_DATA = re.compile(r"^data:image/[^;]+;base64,(.+)$", re.S)


def sanitize_data_url(url, threshold=160):
    """把 data:image/... 转成高对比黑白 JPEG data URL；失败返回空串。"""
    m = _DATA.match(str(url or "").strip())
    if not m:
        return ""
    try:
        raw = base64.b64decode(m.group(1), validate=False)
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        gray = ImageOps.grayscale(img)
        bw = gray.point(lambda x: 255 if x > threshold else 0)
        out = io.BytesIO()
        bw.convert("RGB").save(out, "JPEG", quality=92)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return ""


def looks_like_image_filter(detail):
    return bool(re.search(
        r"data_inspection_failed|inappropriate\s+content|内容审核|图片.*审核",
        str(detail or ""), re.I))


def sanitize_messages(messages):
    """原地把所有 image_url 换成黑白版；返回是否改过。"""
    changed = False
    for message in messages or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url") or {}
            url = image.get("url") if isinstance(image, dict) else ""
            safe = sanitize_data_url(url)
            if safe:
                part["image_url"] = {"url": safe, "detail": "high"}
                changed = True
    return changed
