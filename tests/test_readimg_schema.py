from deck import settings
from deck.tools import active_specs


def _read_img_spec():
    return next(s for s in active_specs()
                if s["function"]["name"] == "read_img")


def test_read_img_prompt_hidden_for_multimodal(monkeypatch):
    monkeypatch.setattr(settings, "chat_supports_image", lambda: True)
    props = _read_img_spec()["function"]["parameters"]["properties"]
    assert "prompt" not in props
    assert "path" in props


def test_read_img_prompt_visible_for_text_fallback(monkeypatch):
    monkeypatch.setattr(settings, "chat_supports_image", lambda: False)
    props = _read_img_spec()["function"]["parameters"]["properties"]
    assert "prompt" in props
    assert "path" in props
