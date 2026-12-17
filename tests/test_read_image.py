import random

from PIL import Image

from deck import settings
from deck.tools import docs


def _make_png(path):
    # 随机噪点保证文件超过 MIN_IMAGE_BYTES（6KB），避免被当成图标
    rnd = random.Random(7)
    img = Image.new("RGB", (800, 600))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                 for _ in range(800 * 600)])
    img.save(path, "PNG")


def test_chat_supports_image_uses_same_model(monkeypatch):
    monkeypatch.setattr(settings, "_cache", {
        "model": "same-model", "vision_model": "same-model", "chat_multimodal": None,
    })
    assert settings.chat_supports_image() is True


def test_chat_supports_image_respects_explicit_false(monkeypatch):
    monkeypatch.setattr(settings, "_cache", {
        "model": "same-model", "vision_model": "same-model", "chat_multimodal": False,
    })
    assert settings.chat_supports_image() is False


def test_read_img_direct_returns_image_marker(monkeypatch, tmp_path):
    path = str(tmp_path / "sample.png")
    _make_png(path)
    monkeypatch.setattr(docs.settings, "chat_supports_image", lambda: True)
    monkeypatch.setattr(docs, "safe_path", lambda p: path)
    result = docs.read_img("sample.png")
    assert "__taffy_image__" in result
    got = docs.consume_image_result(result)
    assert got is not None
    _, url, width, height = got
    assert url.startswith("data:image/jpeg;base64,")
    assert width > 0 and height > 0

