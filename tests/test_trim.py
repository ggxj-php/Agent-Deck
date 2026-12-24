"""_trim_history 回归：当前这轮搜到的结果不能被裁掉（否则模型会自相矛盾）。"""
from deck import core
from deck.core import _rehydrate, _trim_history


def _round(i):
    return [
        {"role": "assistant", "content": f"第{i}轮", "tool_calls": [
            {"id": f"c{i}", "type": "function",
             "function": {"name": "search_knowledge", "arguments": '{"keyword":"x"}'}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": "知识库原题内容"},
    ]


def test_当前轮的工具结果全部保留():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "做题"}]
    for i in range(6):          # 同一轮里调了 6 次工具
        msgs += _round(i)
    out = _trim_history(msgs)
    kept = [m for m in out if m.get("role") == "tool"]
    assert len(kept) == 6, "当前这轮的工具结果被裁掉了"


def test_内部图片消息不会把本轮工具结果变成旧轮次():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "读多张图"}]
    for i in range(6):
        msgs += _round(i)
        msgs.append(
            {
                "role": "user",
                "internal": True,
                "content": [
                    {"type": "text", "text": f"[系统自动附加图片] pages/img{i}.jpg"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,AA{i}"},
                    },
                ],
            }
        )
    out = _trim_history(msgs)
    kept = [m for m in out if m.get("role") == "tool"]
    assert len(kept) == 6, "内部图片消息被误当成新用户轮次，破坏了工具历史前缀"


def test_重水合忽略内部图片消息并保留上传图(monkeypatch):
    monkeypatch.setattr(core.uploads, "data_url", lambda aid, owner=None: f"data:image/png;base64,{aid}")
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "看这张图\n[图片 #abcdef uploads/a.png：示例]"},
        {"role": "user", "internal": True, "content": [{"type": "text", "text": "内部图"}]},
        {"role": "assistant", "content": "好"},
        {"role": "user", "internal": True, "content": [{"type": "text", "text": "内部图2"}]},
    ]
    out = _rehydrate(msgs)
    content = out[1]["content"]
    assert isinstance(content, list)
    assert any(p.get("type") == "image_url" for p in content)
