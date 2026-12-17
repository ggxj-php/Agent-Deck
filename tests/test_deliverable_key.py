from deck.core import _downgrade_artifact_marker


def test_downgrade_old_deliverable_marker():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "旧图\n\n[[artifact:0123456789abcdef|旧图|deliverable]]"},
        {"role": "assistant", "content": "新图\n\n[[artifact:fedcba9876543210|新图|deliverable]]"},
    ]
    _downgrade_artifact_marker(messages, "0123456789abcdef")
    assert "0123456789abcdef|旧图|deliverable" not in messages[1]["content"]
    assert "[[artifact:0123456789abcdef|旧图]]" in messages[1]["content"]
    assert "fedcba9876543210|新图|deliverable" in messages[2]["content"]
