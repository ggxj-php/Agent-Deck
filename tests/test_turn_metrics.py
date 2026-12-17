"""turn_metrics：生成器生命周期（完成 / 取消 / 异常）、多轮累计、交错隔离、故障隔离。

只通过 observability.snapshot() 断言结果，不碰采集器内部状态。
"""
import pytest

from deck import observability, turn_metrics


@pytest.fixture(autouse=True)
def clean():
    observability.reset()
    yield
    observability.reset()


def last_turn():
    snap = observability.snapshot()
    assert snap["scope"]["turns"] >= 1, "这一轮没有被观测到"
    return snap["recent"][0]


def content(text="hi"):
    return {"type": "content", "text": text}


def test_正常完成_事件原样透传并汇总():
    events = [
        {"type": "thinking", "text": "想"},
        {"type": "content", "text": ""},        # 空 content 不算首字
        {"type": "content", "text": "你好"},
        {"type": "content", "text": "世界"},
        {"type": "done", "context": {}},
    ]

    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "hi"}],
            "paper-writing", "route")
        turn_metrics.usage_received(
            {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 30})
        turn_metrics.tool_started("read_file")
        for event in events:
            yield event

    got = list(stream())
    assert got == events
    assert all(seen is origin for seen, origin in zip(got, events))   # 事件对象不变
    turn = last_turn()
    assert turn["status"] == "ok"
    assert turn["rounds"] == 1
    assert turn["prompt_chars"] == len("sys")
    assert turn["skill"] == "paper-writing" and turn["skill_source"] == "route"
    assert turn["prompt_tokens"] == 100
    assert turn["completion_tokens"] == 20
    assert turn["cached_tokens"] == 30
    assert turn["tools"] == {"read_file": 1}
    assert turn["elapsed_ms"] is not None and turn["elapsed_ms"] >= 0
    assert 0 <= turn["first_token_ms"] <= turn["elapsed_ms"]


def test_多轮累计_首字与系统提示只按首次请求():
    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "S1"}], "skilla", "route")
        turn_metrics.usage_received(
            {"prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": 1})
        turn_metrics.tool_started("a")
        turn_metrics.tool_started("a")
        yield content()
        turn_metrics.request_started(
            [{"role": "system", "content": "S2"}], "skillb", "sticky")
        turn_metrics.usage_received(
            {"prompt_tokens": 20, "completion_tokens": 3, "cached_tokens": 4})
        turn_metrics.tool_started("b")
        yield {"type": "done"}

    list(stream())
    turn = last_turn()
    assert turn["rounds"] == 2
    assert turn["prompt_tokens"] == 30
    assert turn["completion_tokens"] == 5
    assert turn["cached_tokens"] == 5
    assert turn["prompt_chars"] == len("S1")          # 只记首次主模型请求
    assert turn["skill"] == "skilla" and turn["skill_source"] == "route"
    assert turn["tools"] == {"a": 2, "b": 1}


def test_缺字段记未知不假装零():
    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started([{"role": "user", "content": "hi"}], None, None)
        turn_metrics.usage_received({"prompt_tokens": 10})   # completion / cached 缺
        yield content()

    list(stream())
    turn = last_turn()
    assert turn["prompt_tokens"] == 10
    assert turn["completion_tokens"] is None
    assert turn["cached_tokens"] is None
    assert turn["prompt_chars"] is None                  # 没有 system
    assert turn["skill"] is None
    assert turn["skill_source"] == "unknown"


def test_没收到usage的请求token全未知():
    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "s"}], None, None)
        yield content()

    list(stream())
    turn = last_turn()
    assert turn["rounds"] == 1
    assert turn["first_token_ms"] is not None
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert turn[key] is None, key


def test_close记取消并把close传给内层():
    closed = []

    @turn_metrics.observe_turn
    def stream():
        try:
            turn_metrics.request_started(
                [{"role": "system", "content": "s"}], None, None)
            turn_metrics.usage_received(
                {"prompt_tokens": 5, "completion_tokens": 1})
            yield content("a")
            turn_metrics.tool_started("never")     # 取消后不该执行
            yield {"type": "done"}
        finally:
            closed.append(True)

    gen = stream()
    assert next(gen) == content("a")
    gen.close()
    assert closed == [True]                        # close 显式传到内层
    turn = last_turn()
    assert turn["status"] == "cancelled"
    assert turn["prompt_tokens"] == 5
    assert turn["completion_tokens"] == 1
    assert turn["cached_tokens"] is None
    assert turn["tools"] == {}


def test_从未启动的生成器close不记数():
    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "s"}], None, None)
        yield content()

    gen = stream()
    gen.close()
    assert observability.snapshot()["scope"]["turns"] == 0


def test_内层异常原样抛出并记error():
    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "s"}], None, None)
        yield content()
        raise ValueError("boom")

    gen = stream()
    assert next(gen) == content()
    with pytest.raises(ValueError, match="boom"):
        next(gen)
    assert last_turn()["status"] == "error"


def test_error事件不改yield只改状态():
    events = [{"type": "error", "message": "x"}, {"type": "done"}]

    @turn_metrics.observe_turn
    def stream():
        for event in events:
            yield event

    assert list(stream()) == events
    turn = last_turn()
    assert turn["status"] == "error"
    assert turn["first_token_ms"] is None
    assert turn["rounds"] == 0


def test_统计故障不影响生成器(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("stats down")

    monkeypatch.setattr(observability, "record_turn", broken)

    @turn_metrics.observe_turn
    def stream():
        turn_metrics.request_started(
            [{"role": "system", "content": "s"}], None, None)
        yield content("a")
        yield {"type": "done"}

    assert list(stream()) == [content("a"), {"type": "done"}]


def test_生成器外交互无副作用():
    turn_metrics.request_started(
        [{"role": "system", "content": "s"}], "x", "route")
    turn_metrics.usage_received({"prompt_tokens": 99})
    turn_metrics.tool_started("outside")
    assert observability.snapshot()["scope"]["turns"] == 0


def test_交错生成器不串数据():
    @turn_metrics.observe_turn
    def stream(skill):
        turn_metrics.request_started(
            [{"role": "system", "content": skill}], skill, "route")
        turn_metrics.usage_received(
            {"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0})
        yield content(skill)
        turn_metrics.request_started(
            [{"role": "system", "content": skill}], skill, "route")
        turn_metrics.usage_received(
            {"prompt_tokens": 2, "completion_tokens": 2, "cached_tokens": 0})
        yield {"type": "done"}

    first = stream("skilla")
    second = stream("skillb")
    assert next(first) == content("skilla")
    assert next(second) == content("skillb")
    # 此刻两个生成器都停在 yield，ContextVar 已复位：外面调用不会记到任何一轮
    turn_metrics.request_started(
        [{"role": "system", "content": "OUTSIDE"}], "outside", "route")
    turn_metrics.tool_started("outside")
    list(first)
    list(second)

    rows = observability.snapshot()["recent"]
    assert len(rows) == 2
    by_skill = {row["skill"]: row for row in rows}
    assert set(by_skill) == {"skilla", "skillb"}
    for skill, row in by_skill.items():
        assert row["rounds"] == 2
        assert row["prompt_chars"] == len(skill)
        assert row["prompt_tokens"] == 3
        assert row["completion_tokens"] == 3
        assert row["cached_tokens"] == 0
        assert row["tools"] == {}


def test_装饰器保留函数元信息():
    def ask_stream(self, user_input):
        yield {"type": "done"}

    wrapped = turn_metrics.observe_turn(ask_stream)
    assert wrapped.__name__ == "ask_stream"
    assert wrapped.__wrapped__ is ask_stream
