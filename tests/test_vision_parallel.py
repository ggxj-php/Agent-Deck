import threading

from deck import llm, settings, uploads
from deck.tools import docs


def test_read_img_tiles_run_in_parallel(monkeypatch, tmp_path):
    path = tmp_path / "long.jpg"
    from PIL import Image
    Image.new('RGB', (200, 1800)).save(path)
    # 显式关掉多模态直通，测的是视觉转录的分块并发路径
    monkeypatch.setattr(docs.settings, "chat_supports_image", lambda: False)
    monkeypatch.setattr(docs, "safe_path", lambda p: str(path))
    monkeypatch.setattr(docs, "VISION_PARALLEL", 3)
    monkeypatch.setattr(docs, "_vision_tiles", lambda data: [
        ("一", b"1"), ("二", b"2"), ("三", b"3")
    ])
    barrier = threading.Barrier(3, timeout=3)

    def fake_describe(data, prompt=""):
        barrier.wait()
        return "段" + data.decode(), ""

    monkeypatch.setattr(docs, "_describe_image", fake_describe)
    out = docs.read_img("long.jpg")
    assert "段1" in out and "段2" in out and "段3" in out


def test_chat_vision_summaries_run_in_parallel(monkeypatch):
    refs = [{"id": f"id{i}", "path": f"p{i}.jpg"} for i in range(3)]
    monkeypatch.setattr(uploads, "data_url", lambda aid, owner=None: "data:image/jpeg;base64,eA==")
    monkeypatch.setattr(settings, "vision_model", lambda: "vision")
    monkeypatch.setattr(settings, "key_for", lambda vision=False: "key")
    monkeypatch.setattr(settings, "base_url_for", lambda vision=False: "http://vision")
    barrier = threading.Barrier(3, timeout=3)

    def fake_complete(messages, **kwargs):
        barrier.wait()
        text = messages[0]["content"][0]["text"]
        assert "摘要" in text
        return "这张图有内容"

    monkeypatch.setattr(llm, "complete", fake_complete)
    out = uploads.summarize(refs)
    assert set(out) == {"id0", "id1", "id2"}
