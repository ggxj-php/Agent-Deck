"""流式 usage 字段：缓存命中兼容 DeepSeek/OpenAI；用量缺失为 None、显式 0 保留。"""
from types import SimpleNamespace

from deck import llm


def _delta(content=None):
    return SimpleNamespace(reasoning_content=None, content=content, tool_calls=None)


def _usage_events(usage_obj):
    """喂一个只带 usage 的分片 + 一个正文分片，取回 usage 事件里的字典。"""
    chunks = [
        SimpleNamespace(usage=usage_obj, choices=[]),
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(finish_reason="stop", delta=_delta("好"))],
        ),
    ]
    events = list(llm._consume_stream(chunks, "test-model"))
    return [payload for kind, payload in events if kind == "usage"]


def test_deepseek_取到缓存命中():
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                            prompt_cache_hit_tokens=64)
    event = _usage_events(usage)[0]
    assert event["cached_tokens"] == 64
    assert event["prompt_tokens"] == 100
    assert event["completion_tokens"] == 20


def test_openai_从_details_取到缓存命中():
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=20,
        prompt_tokens_details=SimpleNamespace(cached_tokens=32),
    )
    assert _usage_events(usage)[0]["cached_tokens"] == 32


def test_deepseek_显式零要保留():
    usage = SimpleNamespace(prompt_cache_hit_tokens=0)
    value = _usage_events(usage)[0]["cached_tokens"]
    assert value == 0 and value is not None


def test_openai_显式零要保留():
    usage = SimpleNamespace(prompt_tokens_details=SimpleNamespace(cached_tokens=0))
    value = _usage_events(usage)[0]["cached_tokens"]
    assert value == 0 and value is not None


def test_未上报返回None():
    usage = SimpleNamespace(prompt_tokens=1, completion_tokens=2)
    event = _usage_events(usage)[0]
    assert event["cached_tokens"] is None
    assert event["prompt_tokens"] == 1
    assert event["completion_tokens"] == 2


def test_未上报的prompt和completion为None():
    event = _usage_events(SimpleNamespace(prompt_cache_hit_tokens=5))[0]
    assert event["prompt_tokens"] is None
    assert event["completion_tokens"] is None
    assert event["cached_tokens"] == 5


def test_prompt和completion显式零要保留():
    event = _usage_events(SimpleNamespace(prompt_tokens=0, completion_tokens=0))[0]
    assert event["prompt_tokens"] == 0 and event["prompt_tokens"] is not None
    assert event["completion_tokens"] == 0 and event["completion_tokens"] is not None


def test_字典形式的usage也支持():
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 3,
        "prompt_tokens_details": {"cached_tokens": 8},
    }
    event = _usage_events(usage)[0]
    assert event["prompt_tokens"] == 10
    assert event["completion_tokens"] == 3
    assert event["cached_tokens"] == 8


def test_deepseek字典形式也支持():
    event = _usage_events({"prompt_cache_hit_tokens": 0})[0]
    assert event["prompt_tokens"] is None
    assert event["completion_tokens"] is None
    assert event["cached_tokens"] == 0


def test_其他字段原样保留():
    usage = SimpleNamespace(
        prompt_tokens=7,
        completion_tokens=9,
        prompt_tokens_details=SimpleNamespace(cached_tokens=4),
    )
    assert _usage_events(usage)[0] == {
        "prompt_tokens": 7,
        "completion_tokens": 9,
        "cached_tokens": 4,
    }
