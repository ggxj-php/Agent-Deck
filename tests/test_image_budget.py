import copy

from deck import context


def _img(chars=8):
    return {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64," + "A" * chars},
    }


def _messages(count, chars=8, path_prefix="pages/img"):
    out = []
    for i in range(count):
        out.append(
            {
                "role": "user",
                "internal": True,
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"[系统自动附加图片] {path_prefix}{i}.jpg。"
                            "这是工具读取的资料图片，不是用户新发的消息；请直接结合图片回答。"
                        ),
                    },
                    _img(chars),
                ],
            }
        )
    return out


def test_image_budget_count_uses_quantum():
    total = context.offload_count_for_image_budget(
        _messages(10), max_images=8, max_bytes=10**9,
        count_quantum=4, byte_quantum=1,
    )
    assert total == 4
    projected, removed = context.apply_image_budget(
        _messages(10), max_images=8, max_bytes=10**9,
        count_quantum=4, byte_quantum=1,
    )
    assert removed == 4
    assert context.count_images(projected) == 6
    assert "image omitted" in projected[0]["content"][1]["text"]
    assert "pages/img0.jpg" in projected[0]["content"][1]["text"]
    assert projected[-1]["content"][1]["type"] == "image_url"


def test_image_budget_byte_limit_keeps_prefix_projection_immutable():
    messages = _messages(3, chars=400)
    before = copy.deepcopy(messages)
    projected, removed = context.apply_image_budget(
        messages, max_images=100, max_bytes=700,
        count_quantum=8, byte_quantum=200,
    )
    assert removed == 2
    assert context.count_images(projected) == 1
    assert messages == before


def test_image_budget_growth_is_monotonic_in_whole_batches():
    counts = [
        context.offload_count_for_image_budget(
            _messages(n), max_images=8, max_bytes=10**9,
            count_quantum=4, byte_quantum=1,
        )
        for n in range(1, 15)
    ]
    assert counts == [0] * 8 + [4, 4, 4, 4, 8, 8]


def test_current_task_31_images_drops_oldest_to_budget():
    messages = _messages(31, chars=600_000)
    projected, removed = context.apply_image_budget(
        messages, max_images=8, max_bytes=8 * 1024 * 1024,
        count_quantum=4, byte_quantum=2 * 1024 * 1024,
    )
    assert removed == 24
    assert context.count_images(projected) == 7
    assert sum(context._image_request_lengths(projected)) <= 8 * 1024 * 1024


def test_default_image_budget_matches_dsh_deepseek_and_keeps_31_images():
    from deck import config

    assert config.IMAGE_OFFLOAD_MAX == 600
    assert config.IMAGE_OFFLOAD_MAX_BYTES == 128 * 1024 * 1024
    assert config.IMAGE_OFFLOAD_COUNT_QUANTUM == 20
    assert config.IMAGE_OFFLOAD_BYTE_QUANTUM == 1
    messages = _messages(31, chars=600_000)
    projected, removed = context.apply_image_budget(messages)
    assert removed == 0
    assert projected is messages


def test_missing_image_part_does_not_misassign_placeholder_path():
    messages = [
        {
            "role": "user",
            "internal": True,
            "content": [
                {
                    "type": "text",
                    "text": (
                        "[系统自动附加图片] pages/a.jpg。这是工具读取的资料图片，不是用户新发的消息；"
                        "请直接结合图片回答。\n"
                        "[系统自动附加图片] pages/b.jpg。这是工具读取的资料图片，不是用户新发的消息；"
                        "请直接结合图片回答。"
                    ),
                },
                _img(8),
            ],
        }
    ]
    removed = context.offload_oldest_images(messages, 1)
    assert removed == 1
    placeholder = next(
        part["text"] for part in messages[0]["content"]
        if isinstance(part, dict) and part.get("type") == "text"
        and "image omitted" in str(part.get("text") or "")
    )
    assert "pages/a.jpg" not in placeholder
    assert "pages/b.jpg" not in placeholder
    assert "No local normalized image path" in placeholder


def test_byte_quantum_one_does_not_over_offload_across_requests():
    max_bytes = 10 * 1024 * 1024
    first = _messages(13, chars=1024 * 1024)
    projected, removed = context.apply_image_budget(
        first, max_images=600, max_bytes=max_bytes,
        count_quantum=20, byte_quantum=1,
    )
    assert removed == 3
    assert context.count_images(projected) == 10

    second = _messages(19, chars=1024 * 1024)
    projected, removed = context.apply_image_budget(
        second, max_images=600, max_bytes=max_bytes,
        count_quantum=20, byte_quantum=1,
    )
    assert removed == 9
    assert context.count_images(projected) == 10
    assert sum(context._image_request_lengths(projected)) <= max_bytes
