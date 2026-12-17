from deck import context


def _img(url):
    return {"type": "image_url", "image_url": {"url": url}}


def test_offloads_before_today_keeps_today_and_current():
    yesterday = 1000.0
    today = 90000.0
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "_ts": yesterday,
         "content": [{"type": "text", "text": "old"}, _img("old-a")]},
        {"role": "user", "_ts": today,
         "content": [{"type": "text", "text": "today"}, _img("today-a")]},
        {"role": "user",
         "content": [{"type": "text", "text": "current"}, _img("current-a")]},
    ]
    removed = context.offload_images_before_today(messages, cutoff=50000.0)
    assert removed == 1
    assert messages[1]["content"][1]["type"] == "text"
    assert messages[2]["content"][1]["type"] == "image_url"
    assert messages[3]["content"][1]["type"] == "image_url"


def test_no_old_images_no_change():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "_ts": 90000.0,
         "content": [_img("today-a")]},
    ]
    assert context.offload_images_before_today(messages, cutoff=50000.0) == 0
