import pytest

from deck import settings, tools
from deck.kb import local_bge
from deck.tools import deepseek_tools, search


@pytest.fixture
def engine(monkeypatch):
    rows, paid, enriched = [], [], []
    monkeypatch.setattr(search, "_CACHE", {})
    monkeypatch.setattr(search, "SEARCH_CACHE_TTL", 60)
    monkeypatch.setattr(settings, "premium_key", lambda: "fake")
    monkeypatch.setattr(settings, "tool_groups", lambda: ["web", "ultra"])
    monkeypatch.setattr(settings, "embed_switch", lambda: False)
    monkeypatch.setattr(search, "ENGINES", [{"name": "测试引擎"}])
    monkeypatch.setattr(search, "_try_engine", lambda e, q, n: (rows[:n], ""))
    monkeypatch.setattr(search, "_enrich", lambda items: enriched.extend(items))

    def ultra(query, count, **kw):
        paid.append((query, count, kw))
        return "共 1 条（按相关度/权威度排序）：\n[1] 专业答案\n    URL: https://example.org/ok"

    monkeypatch.setattr(deepseek_tools, "ultra_search", ultra)
    return rows, paid, enriched


def item(title, snippet=""):
    return dict(title=title, snippet=snippet, url="https://example.org/" + title)


def test_rank_before_enrich_and_limit(engine):
    rows, paid, enriched = engine
    rows.extend([item("JavaScript 2025"), item("Java 2026"), item("Java 2026")])
    text = search.web_search("java 2026", 1)
    assert "相关度 100/100" in text and "关键词" in text
    assert "JavaScript" not in text and not paid and enriched[0]["title"] == "Java 2026"


def test_low_individual_scores_route_only_once_and_obey_switch(engine, monkeypatch):
    rows, paid, enriched = engine
    rows.extend([item("长春"), item("天气"), item("宽城区")])
    q = "长春 宽城区 天气"
    text = search.web_search(q)
    assert "ultra_search" in text and "专业答案" in text and "/100" in text
    assert search.web_search(q) == text and len(paid) == 1 and not enriched
    assert paid[0][:2] == (q, 5) and not paid[0][2].get("need_content")
    monkeypatch.setattr(settings, "tool_groups", lambda: ["web"])
    assert "专业答案" not in search.web_search(q) and len(paid) == 1


@pytest.mark.parametrize("bad", ["错误：secret", "共 0 条（按相关度/权威度排序）：", None])
def test_failed_upgrade_keeps_untrusted_sources(engine, monkeypatch, bad):
    rows, paid, _ = engine
    rows.append(item("旧网页"))

    def fail(**kw):
        paid.append(kw)
        if bad is None:
            raise TimeoutError("secret")
        return bad

    monkeypatch.setattr(deepseek_tools, "ultra_search", fail)
    _, out = tools.execute("web_search", '{"keyword":"长春天气"}')
    assert len(paid) == 1 and "旧网页" in out and "相关度偏低" in out
    assert "secret" not in out and "外部内容开始" in out


def test_empty_and_no_key_and_secret(engine, monkeypatch):
    _, paid, _ = engine
    assert "专业答案" in search.web_search("无候选")
    search.web_search("密码：abc123456")
    monkeypatch.setattr(settings, "premium_key", lambda: "")
    assert "专业答案" not in search.web_search("无候选") and len(paid) == 1
    assert "错误" in search.web_search("  ")


def test_local_batch_semantic_match_and_timeout(engine, monkeypatch):
    import numpy as np

    rows, paid, enriched = engine
    rows.extend([item("娱乐新闻"), item("如何修复汽车")])
    calls = []

    def request(texts, kind, timeout):
        calls.append((kind, len(texts), timeout))
        return [
            np.array([1.0, 0.0]) if text != "娱乐新闻" else np.array([0.0, 1.0]) for text in texts
        ]

    monkeypatch.setattr(settings, "embed_switch", lambda: True)
    monkeypatch.setattr(settings, "embed_backend", lambda: "local")
    monkeypatch.setattr(local_bge, "enabled", lambda: True)
    monkeypatch.setattr(local_bge, "_request", request)
    text = search.web_search("车辆维修")
    assert "向量" in text and text.index("如何修复汽车") < text.index("娱乐新闻") and not paid
    assert [c[:2] for c in calls] == [("query", 1), ("passage", 2)]
    assert max(c[2] for c in calls) <= 1

    def offline(*args):
        raise local_bge.LocalBgeError("offline")

    monkeypatch.setattr(local_bge, "_request", offline)
    assert "关键词" in search.web_search("娱乐新闻") and not paid
    assert "专业答案" in search.web_search("明日降雨") and len(paid) == 1


def test_exact_ascii_and_number_boundaries(engine):
    rows, paid, _ = engine
    rows.append(item("JavaScript 20250"))
    assert "专业答案" in search.web_search("java 2025")
    rows.append(item("2025"))
    assert "100/100" in search.web_search("2025") and len(paid) == 1


def test_turn_scope_applies_to_background_and_cache(engine, monkeypatch):
    from deck import core
    from deck.tools import jobs

    _, paid, _ = engine
    pending = []
    monkeypatch.setattr(jobs, "start_job", lambda name, fn, **kw: pending.append(fn) or "queued")
    assert "专业答案" in search.web_search("低分")
    call = {"function": {"arguments": '{"keyword":"低分","background":true}'}}
    core._safe_execute_owned("web_search", call, 1, "s", {"web_search"})
    assert "专业答案" not in pending[0]() and len(paid) == 1


def test_broken_engine_falls_back_once(engine, monkeypatch):
    def broken(*args):
        raise ValueError("secret")

    monkeypatch.setattr(search, "_try_engine", broken)
    assert "专业答案" in search.web_search("跑题") and len(engine[1]) == 1


def test_two_fish_do_not_double_pay(engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2, timeout=3)

    def collect(*args):
        barrier.wait()
        return [], []

    monkeypatch.setattr(search, "_collect", collect)
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(search.web_search, ["共享问题"] * 2))
    assert "专业答案" in replies[0] and replies[0] == replies[1]
    assert len(engine[1]) == 1
