"""知识库混合检索：各路独立门槛、融合去重截断、检索缓存与索引代次。

这几条规则放在一起测：
  · 每一路先用自己的证据判相关（词匹配看查询词覆盖率、英文看译词覆盖率、向量看原始
    余弦），再融合、去重、截断取前 top_k；
  · 前排被判不相关的要能由后面的候补补足，低分候选不能占 top_k 名额；
  · 检索结果缓存绑定进程内索引代次；建索引期间的提示不进缓存；
  · 建好但空库要和「还没就绪」分开说。
"""

from types import SimpleNamespace

import numpy as np
import pytest

from deck import kb as kb_module
from deck import sandbox
from deck.kb import index as kb_index
from deck.tools import kb as kb_tool


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """不依赖 jieba 分词结果，并隔离查询缓存和 sandbox 归属。"""
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    kb_tool._CACHE.clear()
    monkeypatch.setattr(kb_index, "_segment", lambda text: str(text or "").lower().split())
    monkeypatch.setattr(kb_index, "expand", lambda text: [])
    monkeypatch.setattr(kb_index.translate, "to_english", lambda query: "")
    yield
    kb_tool._CACHE.clear()
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _make_kb(specs, vectors=None):
    """手工搭一个 KnowledgeBase（不读盘、不建索引），供检索逻辑用。"""
    kb = kb_index.KnowledgeBase()
    kb.chunks = [
        {"source": "test.txt", "page": 1, "text": text, "tokens": list(tokens)}
        for text, tokens in specs
    ]
    kb._pos = {id(chunk): i for i, chunk in enumerate(kb.chunks)}
    kb._index = kb_index._SparseIndex([chunk["tokens"] for chunk in kb.chunks])
    kb._weights = np.ones(len(kb.chunks), dtype=np.float32)
    kb._chinese = np.array([kb_index._is_chinese(chunk["text"]) for chunk in kb.chunks], dtype=bool)
    if vectors is not None:
        kb._vector = kb_index._VectorIndex(kb_index._normalize(vectors))
    return kb


def _texts(hits):
    return [chunk["text"] for _score, chunk in hits]


def test_pure_vector_hit_survives_without_lexical_overlap(monkeypatch):
    """零词面重合、纯语义 0.95 的命中：不能因为原查询词覆盖率为零被丢掉。"""
    kb = _make_kb(
        [("memory forensics volatile data", []), ("unrelated cooking recipe", [])],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    query_vector = np.array([0.95, 0.3122499], dtype=np.float32)
    monkeypatch.setattr(kb_index.embed, "embed_query", lambda query: query_vector)

    hits = kb.search("内存取证 易失性数据采集", top_k=1)

    assert _texts(hits) == ["memory forensics volatile data"]


def test_low_vector_score_not_ranked(monkeypatch):
    """低分向量（0.50）是噪声：不进排名，也不许占掉 top_k；0.86 的保留。"""
    kb = _make_kb(
        [("weak semantic match", []), ("strong semantic match", [])],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    query_vector = np.array([0.5, 0.8660254], dtype=np.float32)
    monkeypatch.setattr(kb_index.embed, "embed_query", lambda query: query_vector)

    hits = kb.search("没有词面重合的问题", top_k=3)

    assert _texts(hits) == ["strong semantic match"]


def test_english_route_keeps_translated_hits(monkeypatch):
    """英文那一路用译词自己的覆盖率当证据：译词命中的保留，只沾一个泛词的不算。"""
    kb = _make_kb([
        ("memory forensics volatile data acquisition overview",
         ["memory", "forensics", "volatile", "data", "acquisition"]),
        ("data structure algorithm notes", ["data", "structure", "algorithm"]),
        ("cooking recipe book", ["cooking", "recipe", "book"]),
        ("gardening tips", ["gardening", "tips"]),
        ("music theory", ["music", "theory"]),
    ])
    monkeypatch.setattr(
        kb_index.translate,
        "to_english",
        lambda query: "memory forensics volatile data acquisition",
    )

    hits = kb.search("内存取证里易失性数据怎么采集", top_k=3)

    assert _texts(hits) == ["memory forensics volatile data acquisition overview"]


def test_invalid_front_candidates_do_not_occupy_top_k(monkeypatch):
    """前排候选按各路证据被判不相关后，后面的有效候选要补足 top_k。

    低分向量和只沾半截查询词的稀疏候选在旧逻辑里会先占住 RRF 前排，等最后按原查询
    过滤时被丢掉，结果短一截；这里要求过滤发生在融合截断之前。
    """
    kb = _make_kb(
        [
            ("红黑树 插入 旋转 的平衡调整说明", ["红黑树", "插入", "旋转"]),
            ("旋转木马 游乐园 项目", ["旋转"]),
            ("插入 排序 算法", ["插入"]),
            ("red black tree rotation insertion rebalance",
             ["red", "black", "tree", "rotation", "insertion", "rebalance"]),
            ("red black tree rotation", ["red", "black", "tree", "rotation"]),
            ("insertion rebalance notes", ["insertion", "rebalance"]),
        ],
        vectors=[
            [0.0, 1.0],     # 有效稀疏命中：向量相似度 0
            [0.5, 0.866],   # 不合格：低分向量 + 查询词覆盖率不足
            [0.4, 0.9165],  # 不合格：低分向量 + 查询词覆盖率不足
            [0.0, 1.0],
            [0.0, 1.0],
            [0.0, 1.0],
        ],
    )
    query_vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(kb_index.embed, "embed_query", lambda query: query_vector)
    monkeypatch.setattr(
        kb_index.translate,
        "to_english",
        lambda query: "red black tree rotation insertion rebalance",
    )

    hits = kb.search("红黑树 插入 旋转", top_k=3)

    texts = _texts(hits)
    assert len(texts) == 3
    assert set(texts) == {
        "红黑树 插入 旋转 的平衡调整说明",
        "red black tree rotation insertion rebalance",
        "red black tree rotation",
    }
    # 只沾半截查询词 / 只命中译词 2/6 的候选不能混进来占位
    assert "旋转木马 游乐园 项目" not in texts
    assert "插入 排序 算法" not in texts
    assert "insertion rebalance notes" not in texts


def test_build_prompt_not_cached(monkeypatch):
    """建索引期间的提示不能进缓存：索引建好后同一个问题必须能重新查到。"""
    sandbox.set_owner("kb_hybrid_test")
    sandbox.set_session("building")
    calls = []

    def fake_search(query, top_k):
        calls.append((query, top_k))
        return "知识库索引正在后台构建（测试用）"

    monkeypatch.setattr(kb_tool, "search", fake_search)

    first = kb_tool.search_knowledge("构建提示不缓存 的 问题")
    second = kb_tool.search_knowledge("构建提示不缓存 的 问题")

    assert first == "知识库索引正在后台构建（测试用）"
    assert second == first
    assert len(calls) == 2


def test_same_query_refetched_after_index_generation_changes(monkeypatch):
    """缓存 key 含进程内索引代次：索引换代后同题要重新检索，旧结果不能顶上来。"""
    sandbox.set_owner("kb_hybrid_test")
    sandbox.set_session("generation")
    state = {"generation": 1}
    monkeypatch.setattr(kb_module, "generation", lambda: state["generation"], raising=False)
    calls = []

    def fake_search(query, top_k):
        calls.append(query)
        return f"第{len(calls)}版结果"

    monkeypatch.setattr(kb_tool, "search", fake_search)

    assert kb_tool.search_knowledge("同题重查 索引换代 测试") == "第1版结果"

    state["generation"] = 2  # 后台重建完成，新索引换上
    assert kb_tool.search_knowledge("同题重查 索引换代 测试") == "第2版结果"

    # 同一代次内仍然走缓存
    cached = kb_tool.search_knowledge("同题重查 索引换代 测试")
    assert "重复检索" in cached
    assert len(calls) == 2


def test_empty_library_is_not_reported_as_building(monkeypatch):
    """建好但空库 ≠ 还没就绪：前者直接说没有内容，后者才说正在构建并触发建库。"""
    built = []
    monkeypatch.setattr(kb_module, "_kb", None)
    monkeypatch.setattr(kb_module, "_build_bg", lambda reason="": built.append(reason))

    not_ready = kb_module.search("知识库问题")
    assert not_ready.startswith("知识库索引正在")
    assert built == ["首次检索"]
    assert kb_module.relevant("知识库问题") is None

    empty = SimpleNamespace(chunks=[])
    monkeypatch.setattr(kb_module, "_kb", empty)
    built.clear()

    out = kb_module.search("知识库问题")
    assert "正在后台构建" not in out
    assert "空" in out
    assert built == []                       # 别再触发一次建库
    assert kb_module.relevant("知识库问题") is False
    assert kb_module.search_scored("知识库问题") == []
