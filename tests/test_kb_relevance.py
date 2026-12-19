"""知识库相关性门槛与路由判定（通用规则，不针对具体题目）。"""

import numpy as np
import pytest

from deck import kb_router, sandbox
from deck.kb import index as kb_index
from deck.tools import kb as kb_tool


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _postings(rows):
    return {
        term: (np.array(sorted(idx), dtype=int), np.ones(len(idx))) for term, idx in rows.items()
    }


def test_term_coverage_matches_all_terms():
    terms = [("红黑树", 1.0), ("插入", 1.0)]
    post = _postings({"红黑树": [0], "插入": [0]})
    idf = {"红黑树": 8.0, "插入": 5.0}
    cov, max_hit, max_q = kb_index._term_coverage(terms, post, idf, 0)
    assert cov == pytest.approx(1.0)
    assert max_hit == 8.0 and max_q == 8.0
    assert kb_index._relevant_by_terms(terms, post, idf, 0) is True


def test_term_coverage_rejects_generic_term_matches_only():
    # 泛词命中多、高 idf 的内容词没命中 → 覆盖率够但内容词比例不够，判不相关
    terms = [("甲", 1.0), ("乙", 1.0), ("丙", 1.0), ("丁", 1.0)]
    post = _postings({"乙": [0], "丙": [0], "丁": [0]})
    idf = {"甲": 10.0, "乙": 3.0, "丙": 3.0, "丁": 3.0}
    cov, max_hit, max_q = kb_index._term_coverage(terms, post, idf, 0)
    assert cov == pytest.approx(9.0 / 19.0)
    assert max_hit == 3.0 and max_q == 10.0
    assert kb_index._relevant_by_terms(terms, post, idf, 0) is False


def test_relevance_empty_postings():
    terms = [("红黑树", 1.0)]
    assert kb_index._relevant_by_terms(terms, {}, {"红黑树": 8.0}, 0) is False


def test_route_downgrades_when_corpus_has_no_hit(monkeypatch):
    """关键词像知识库主题、但库里实际没内容时：不能再强制模型去检索。"""
    monkeypatch.setattr(kb_router.kb, "relevant", lambda text, top_k=3: False)
    r = kb_router.route("用带泳道的 UML 活动图画出公车使用流程，判断是否符合用车规定")
    assert r is not None
    assert r["force"] is False
    assert "请先调用 search_knowledge 检索" not in r["hint"]


def test_route_does_not_force_without_explicit_request(monkeypatch):
    """知识库命中不等于强制：只有用户明确要求查库才 force，普通技术问题给工具但不逼检索。"""
    monkeypatch.setattr(kb_router.kb, "relevant", lambda text, top_k=3: True)
    r = kb_router.route("红黑树插入旋转的时间复杂度怎么算")
    assert r is not None
    assert r["level"] == "medium"
    assert r["force"] is False
    assert r.get("suppress") is not True
    assert "请先调用 search_knowledge 检索" not in r["hint"]


def test_route_explicit_kb_request_keeps_force(monkeypatch):
    """用户明确要求查知识库时，即使库里没内容也保留强制检索（让模型得到“没找到”）。"""
    monkeypatch.setattr(kb_router.kb, "relevant", lambda text, top_k=3: False)
    r = kb_router.route("知识库里有没有讲红黑树的内容")
    assert r["force"] is True


def test_prefetch_says_not_found_when_no_hits(monkeypatch):
    monkeypatch.setattr(kb_router, "_search", lambda text, top_k=4: "")
    out = kb_router.prefetch_context("用带泳道的 UML 活动图画出公车使用流程")
    assert "【服务端知识库预检索】" not in out
    assert "没有检索到" in out


def test_prefetch_injects_when_hits_exist(monkeypatch):
    monkeypatch.setattr(kb_router, "_search", lambda text, top_k=4: "【红黑树.txt】\n红黑树的插入")
    out = kb_router.prefetch_context("红黑树插入旋转的时间复杂度怎么算")
    assert "【服务端知识库预检索】" in out
    assert "红黑树" in out


def test_search_knowledge_caches_duplicate_queries(monkeypatch):
    calls = []
    monkeypatch.setattr(kb_tool, "search", lambda q, k: calls.append((q, k)) or f"hit:{q}")
    sandbox.set_owner("kb_tool_test")
    sandbox.set_session("s")
    first = kb_tool.search_knowledge("红黑树 插入 旋转 缓存测试")
    second = kb_tool.search_knowledge("红黑树 插入 旋转 缓存测试")
    assert first == "hit:红黑树 插入 旋转 缓存测试"
    assert len(calls) == 1
    assert "重复检索" in second
    kb_tool.search_knowledge("快速排序 复杂度 缓存测试")
    assert len(calls) == 2
