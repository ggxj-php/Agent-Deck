"""本机 BGE 接进索引层：本地向量、纯词缓存复用、后台热切换、OOV 置信度、查询清洗。

用例只碰临时目录和假传输：不连 206、不访问外部网络、不读真实 knowledge/、不起真线程。
"""

from types import SimpleNamespace

import numpy as np
import pytest

from deck import kb as kb_module
from deck.kb import index as kb_index
from deck.kb import local_bge

DIM = local_bge.DIM


def _basis(axis, dim=DIM):
    """512 维单位基向量（本机 BGE 的维度）。"""
    vector = np.zeros(dim, dtype=np.float32)
    vector[axis] = 1.0
    return vector


def _texts(hits):
    return [chunk["text"] for _score, chunk in hits]


def _fake_segment(text):
    """固定切词：按空格切、丢掉几个功能词。不依赖 jieba 版本，规则本身由实现负责。"""
    return [token for token in str(text or "").lower().split() if token not in {"我", "的", "了"}]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """隔离分词 / 术语扩展 / 付费翻译 / 本机开关：默认全是「本地模式之外」的干净状态。"""
    monkeypatch.setattr(kb_index, "_segment", _fake_segment)
    monkeypatch.setattr(kb_index, "expand", lambda text: [])

    def _paid(*args, **kwargs):
        raise AssertionError("本地模式不应调用付费翻译")

    monkeypatch.setattr(kb_index.translate, "to_english", _paid)
    monkeypatch.delenv("TAFFY_KB_BGE_DB", raising=False)
    monkeypatch.delenv("BGE_TOKEN", raising=False)


def _make_kb(specs, vectors=None, local=False):
    """手工搭一个 KnowledgeBase（不读盘、不建索引），供检索逻辑用。"""
    kb = kb_index.KnowledgeBase()
    kb.local = local
    kb.chunks = [
        {"source": "test.txt", "page": 1, "text": text, "tokens": list(tokens)}
        for text, tokens in specs
    ]
    kb._pos = {id(chunk): i for i, chunk in enumerate(kb.chunks)}
    kb._index = kb_index._SparseIndex([chunk["tokens"] for chunk in kb.chunks])
    kb._weights = np.ones(len(kb.chunks), dtype=np.float32)
    kb._chinese = np.array([kb_index._is_chinese(c["text"]) for c in kb.chunks], dtype=bool)
    if vectors is not None:
        kb._vector = kb_index._VectorIndex(np.asarray(vectors, dtype=np.float32))
    return kb


# ---------- 建库：本地向量 / 纯词缓存 ----------


def _prepare_build(tmp_path, monkeypatch, content="内存取证 volatile data acquisition"):
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir(exist_ok=True)
    (knowledge / "a.txt").write_text(content, encoding="utf-8")
    monkeypatch.setattr(kb_index, "KNOWLEDGE_DIR", str(knowledge))
    monkeypatch.setattr(kb_index, "KB_CACHE_PATH", str(tmp_path / ".cache" / "kb.pkl"))
    return knowledge


def _enable_local(monkeypatch, tmp_path, matrix, missing=0):
    monkeypatch.setenv("TAFFY_KB_BGE_DB", str(tmp_path / "kb.sqlite"))
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    monkeypatch.setattr(local_bge, "load_matrix", lambda chunks: (matrix, missing))


def _enable_provider(monkeypatch, max_tokens=0):
    monkeypatch.setattr(kb_index, "EMBED_DIM", 2)
    monkeypatch.setattr(kb_index.embed, "enabled", lambda: True)
    monkeypatch.setattr(kb_index.embed, "signature", lambda: "remote-sig")
    monkeypatch.setattr(kb_index.embed, "max_input_tokens", lambda: max_tokens)
    monkeypatch.setattr(kb_index.embed, "max_input_tokens_known", lambda: True)
    monkeypatch.setattr(kb_index.embed, "probe_note", lambda: "探测说明")
    monkeypatch.setattr(kb_index.embed, "progress", lambda: {})
    monkeypatch.setattr(kb_index.embed, "reset_progress", lambda: None)
    monkeypatch.setattr(
        kb_index.embed, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts]
    )


def _cache():
    return kb_index._load_cache_file()


def test_local_build_uses_pure_word_cache_and_float32_matrix(tmp_path, monkeypatch):
    """本地模式：远程那路不碰、pkl 里不存向量、向量按块序预加载成 float32。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_local(monkeypatch, tmp_path, np.stack([_basis(0)]), 0)

    def _remote(*args, **kwargs):
        raise AssertionError("本地模式不应走向量提供商那一路")

    monkeypatch.setattr(kb_index.embed, "enabled", lambda: True)   # 配了也不许用
    monkeypatch.setattr(kb_index.embed, "signature", _remote)
    monkeypatch.setattr(kb_index.embed, "max_input_tokens", _remote)
    monkeypatch.setattr(kb_index.embed, "embed_texts", _remote)

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb.local is True
    assert kb.embed_note == ""
    assert kb._vector is not None
    assert kb._vector.matrix.dtype == np.float32
    assert kb._vector.matrix.shape == (1, DIM)
    assert kb.vector_missing == 0

    cache = _cache()
    assert cache["embed"] == local_bge.signature()
    assert cache["chunk"]["max_tokens"] == 0                  # 复用纯词（max_tokens=0）分块
    assert all("vectors" not in entry for entry in cache["files"].values())


def test_admin_remote_backend_overrides_configured_local_db(tmp_path, monkeypatch):
    """后台选远程云端后，即使本机向量库环境变量还在，索引也真正走远程那一套。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_local(monkeypatch, tmp_path, np.stack([_basis(0)]), 0)
    _enable_provider(monkeypatch)
    monkeypatch.setattr(kb_index.settings, "embed_backend", lambda: "remote")

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb.local is False
    assert kb._vector is not None
    assert kb.vector_count() == 1
    cache = _cache()
    assert cache["embed"] == "remote-sig"
    assert all("vectors" in entry for entry in cache["files"].values())


def test_local_switch_off_keeps_local_rules_without_vectors(tmp_path, monkeypatch):
    """关闭向量总开关：仍按本机模式的检索规则（不触发付费翻译），只是不加载向量。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_local(monkeypatch, tmp_path, np.stack([_basis(0)]), 0)
    monkeypatch.setattr(
        local_bge, "load_matrix", lambda chunks: pytest.fail("关闭向量后不应加载本机向量")
    )
    monkeypatch.setattr(kb_index.settings, "embed_backend", lambda: "local")
    monkeypatch.setattr(kb_index.settings, "embed_switch", lambda: False)

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb.local is True
    assert kb._vector is None
    assert kb.vector_count() == 0
    cache = _cache()
    assert cache["chunk"]["max_tokens"] == 0
    assert all("vectors" not in entry for entry in cache["files"].values())


def test_local_build_with_unverified_db_still_searches_words(tmp_path, monkeypatch):
    """库签名不符 / 损坏：整库拒绝，但 BM25 照常可用。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_local(monkeypatch, tmp_path, None, missing=1)
    monkeypatch.setattr(
        local_bge, "embed_query", lambda query: pytest.fail("没有可用向量库时不该编码查询")
    )

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb._vector is None
    assert "本机向量库" in kb.vector_error
    assert _texts(kb.search("内存取证", 3)) == ["内存取证 volatile data acquisition"]


def test_vector_index_uses_preloaded_float32_matrix_directly():
    """float32 矩阵直接 `matrix @ query`：还按块升精度转 float16 会在这儿炸掉。"""

    class _DirectMatrix:
        def __init__(self, rows):
            self._rows = np.asarray(rows, dtype=np.float32)
            self.dtype = self._rows.dtype
            self.shape = self._rows.shape

        def __matmul__(self, query):
            return self._rows @ query

    index = kb_index._VectorIndex(_DirectMatrix([[1.0, 0.0], [0.0, 1.0]]))
    scores = index.scores(np.array([1.0, 0.0], dtype=np.float32))
    np.testing.assert_allclose(scores, [1.0, 0.0], atol=1e-6)

    # 提供商模式的 float16 矩阵保持可用（旧行为不变）
    old = kb_index._VectorIndex(np.eye(2, dtype=np.float16))
    np.testing.assert_allclose(
        old.scores(np.array([0.0, 1.0], dtype=np.float32)), [0.0, 1.0], atol=1e-6
    )


# ---------- 检索：本地那几路 ----------


def test_local_search_uses_lexicon_terms_not_paid_translation(monkeypatch):
    """本地模式不花翻译的钱：英文那一路改用 lexicon.expand 的英文术语。"""
    kb = _make_kb(
        [
            ("喜欢的一篇文章", ["喜欢"]),
            (
                "memory forensics volatile data acquisition",
                ["memory", "forensics", "volatile", "data", "acquisition"],
            ),
            ("cooking recipe book", ["cooking", "recipe", "book"]),
        ],
        local=True,
    )
    monkeypatch.setattr(kb_index, "expand", lambda text: ["memory", "forensics"])
    monkeypatch.setattr(local_bge, "embed_query", lambda query: None)

    hits = kb.search("内存取证 易失性数据", 2)

    assert _texts(hits) == ["memory forensics volatile data acquisition"]


def test_local_vector_route_survives_without_lexical_overlap(monkeypatch):
    """零词面重合、纯语义命中的块不能被原查询那一路的过滤杀掉。"""
    kb = _make_kb(
        [("memory forensics volatile data", []), ("cooking recipe book", [])],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
        local=True,
    )
    monkeypatch.setattr(
        local_bge, "embed_query", lambda query: np.array([1.0, 0.0], dtype=np.float32)
    )

    assert _texts(kb.search("内存取证 易失性", 1)) == ["memory forensics volatile data"]


def test_local_sparse_route_ignores_oov_driven_false_hits(monkeypatch):
    """本地模式：查询里库里没有的词不能再被分母忽略，凑出 100% 覆盖率强制命中。"""
    monkeypatch.setattr(kb_index.translate, "to_english", lambda query: "")
    kb = _make_kb(
        [
            ("喜欢 的 一篇 文章", ["喜欢"]),
            ("猫咪 绝育 手术 说明", ["猫咪", "绝育"]),
            ("完全 不相干 的 内容", ["完全", "不相干", "内容"]),
        ],
        local=True,
    )

    # 只有「喜欢」有 idf：分母要算上 OOV 的「喝」「咖啡」，覆盖率 1/3 < 门槛
    assert kb.search("我 喜欢 喝 咖啡", 3) == []
    # 6 个词只出现 2 个：覆盖率 2/6 < 门槛，不能强制检索
    assert kb.search("猫咪 绝育 手术 恢复 护理 饮食", 3) == []
    # 真的都认识时照常命中
    assert _texts(kb.search("猫咪 绝育", 3)) == ["猫咪 绝育 手术 说明"]

    # 旧模式行为不变：同样的数据仍按原来的「只看已知词」覆盖率规则命中
    kb.local = False
    assert _texts(kb.search("猫咪 绝育 手术 恢复 护理 饮食", 1)) == ["猫咪 绝育 手术 说明"]


@pytest.mark.parametrize(
    "specs",
    [
        [("内存取证 说明", ["内存取证"])],
        [("内存取证 说明", ["内存取证"]), ("烹饪 食谱 菜谱", ["烹饪", "食谱"])],
    ],
)
def test_small_library_exact_word_hit_survives(specs):
    """1~2 块的极小语料：所有块都含该词、idf 全非正时，精确词命中不能消失。"""
    kb = _make_kb(specs, local=True)
    assert _texts(kb.search("内存取证", 3)) == ["内存取证 说明"]


def test_local_search_strips_attachment_and_checkpoint_markers(monkeypatch):
    """本地模式检索前剥掉附件清单 / 上一轮中断检查点及后文，不把附件路径发出去。"""
    kb = _make_kb(
        [
            ("红黑树 插入 旋转 的平衡调整", ["红黑树", "插入", "旋转"]),
            ("memory forensics volatile data", ["memory", "forensics", "volatile", "data"]),
            ("cooking recipe book", ["cooking", "recipe", "book"]),
        ],
        vectors=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        local=True,
    )
    encoded = []
    monkeypatch.setattr(local_bge, "embed_query", lambda query: encoded.append(query))

    hits = kb.search("红黑树 插入 [附件 #1 /root/.cache/upload/题图.png 这张图的内容", 3)

    assert _texts(hits)[:1] == ["红黑树 插入 旋转 的平衡调整"]
    assert encoded == ["红黑树 插入"]              # 附件路径没进检索 / 没发给本机向量服务

    # 整段都是附件 / 断点信息：直接当没问，不检索、不编码
    assert kb.search("[附件 #2 报告.pdf", 3) == []
    assert kb.search("【上一轮中断检查点】继续写代码 红黑树", 3) == []
    assert encoded == ["红黑树 插入"]


# ---------- 旧提供商模式不受影响 ----------


def test_provider_mode_unchanged(tmp_path, monkeypatch):
    """没开本地库时：还是老样子——pkl 存向量、块长按探测上限、英文路走付费翻译。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_provider(monkeypatch, max_tokens=512)

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb.local is False
    assert kb._vector is not None and kb._vector.matrix.dtype == np.float16
    assert kb.max_tokens == 512
    assert kb.embed_note == "探测说明"
    cache = _cache()
    assert cache["embed"] == "remote-sig"
    assert "vectors" in cache["files"]["a.txt"]

    calls = []
    monkeypatch.setattr(
        kb_index.translate, "to_english", lambda query: calls.append(query) or "memory forensics"
    )
    monkeypatch.setattr(
        kb_index.embed, "embed_query", lambda query: np.array([1.0, 0.0], dtype=np.float16)
    )

    assert kb.search("内存取证", 3)
    assert calls == ["内存取证"]


def test_switch_to_local_reuses_chunk_cache_and_strips_remote_vectors(tmp_path, monkeypatch):
    """从提供商模式切到本地：分块复用纯词 pkl，旧 pkl 里的远程向量要清掉。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_provider(monkeypatch, max_tokens=0)
    first = kb_index.KnowledgeBase()
    assert first.build() == 1
    assert "vectors" in _cache()["files"]["a.txt"]

    _enable_local(monkeypatch, tmp_path, np.stack([_basis(0)]), 0)
    monkeypatch.setattr(
        kb_index, "_parse", lambda *args, **kwargs: pytest.fail("纯词缓存应直接复用，不该重解析")
    )

    second = kb_index.KnowledgeBase()
    assert second.build() == 1

    assert second.local is True
    assert second._vector is not None and second._vector.matrix.dtype == np.float32
    cache = _cache()
    assert cache["embed"] == local_bge.signature()
    assert all("vectors" not in entry for entry in cache["files"].values())


def test_missing_vectors_keep_word_search_and_can_be_filled(tmp_path, monkeypatch):
    """新文档还没向量时先能查词；补一批后重新加载矩阵、缺失数清零。"""
    _prepare_build(tmp_path, monkeypatch)
    _enable_local(monkeypatch, tmp_path, np.zeros((1, DIM), dtype=np.float32), missing=1)
    monkeypatch.setattr(local_bge, "embed_query", lambda query: None)

    kb = kb_index.KnowledgeBase()
    assert kb.build() == 1

    assert kb._vector is not None and kb.vector_missing == 1
    assert _texts(kb.search("内存取证", 3)) == ["内存取证 volatile data acquisition"]

    limits = []
    monkeypatch.setattr(
        local_bge, "fill_missing", lambda chunks, limit: limits.append(limit) or 1
    )
    monkeypatch.setattr(local_bge, "load_matrix", lambda chunks: (np.stack([_basis(0)]), 0))

    assert kb.fill_missing_vectors() == 1
    assert limits == [local_bge.FILL_LIMIT]        # 一轮只补一小批
    assert kb.vector_missing == 0
    assert kb.reload_local_vectors() is True
    assert kb.vector_missing == 0


# ---------- 后台热切换 ----------


def _restore_module_state(monkeypatch, kb=None, fp="", generation=0):
    monkeypatch.setattr(kb_module, "_kb", kb)
    monkeypatch.setattr(kb_module, "_kb_fp", fp)
    monkeypatch.setattr(kb_module, "_generation", generation)


def test_refresh_keeps_old_index_and_swaps_after_success(monkeypatch):
    """刷新期间旧索引继续服务；新索引组装成功才换，并 +1 代次。"""
    old = SimpleNamespace(chunks=["old"])
    new = SimpleNamespace(
        chunks=["new"], build=lambda: None, vector_count=lambda: 1, vector_missing=0
    )
    _restore_module_state(monkeypatch, old, "old-fp", 3)
    monkeypatch.setattr(kb_module, "KnowledgeBase", lambda: new)
    monkeypatch.setattr(kb_module, "_fingerprint", lambda: "new-fp")
    monkeypatch.setattr(kb_module, "_start_fill", lambda kb: None)

    assert kb_module._kb is old
    assert kb_module._build() is new

    assert kb_module._kb is new
    assert kb_module._kb_fp == "new-fp"
    assert kb_module.generation() == 4


def test_failed_refresh_keeps_old_index_and_generation(monkeypatch):
    """新索引建失败：旧索引原封不动、代次不涨，不能出现「空窗」。"""
    old = SimpleNamespace(chunks=["old"])

    def boom():
        raise OSError("库坏了")

    _restore_module_state(monkeypatch, old, "old-fp", 3)
    monkeypatch.setattr(kb_module, "KnowledgeBase", lambda: SimpleNamespace(build=boom))
    monkeypatch.setattr(kb_module, "_fingerprint", lambda: "new-fp")

    with pytest.raises(OSError):
        kb_module._build("刷新")

    assert kb_module._kb is old
    assert kb_module._kb_fp == "old-fp"
    assert kb_module.generation() == 3


class _InlineThread:
    """后台线程同步执行：用例不用等，也不留下真线程。"""

    def __init__(self, target=None, daemon=None, name=None, args=()):
        self._target = target
        self._args = args
        self._name = name

    def start(self):
        self._target(*self._args)


def test_background_build_failure_keeps_serving_and_records_error(monkeypatch):
    old = SimpleNamespace(chunks=["old"])

    def boom():
        raise OSError("磁盘只读")

    _restore_module_state(monkeypatch, old, "old-fp", 1)
    monkeypatch.setattr(kb_module, "KnowledgeBase", lambda: SimpleNamespace(build=boom))
    monkeypatch.setattr(kb_module, "_fingerprint", lambda: "new-fp")
    monkeypatch.setattr(kb_module, "_start_fill", lambda kb: None)
    monkeypatch.setattr(kb_module, "threading", SimpleNamespace(Thread=_InlineThread))
    monkeypatch.setattr(
        kb_module,
        "_stats",
        {"building": False, "chunks": 0, "vectors": 0, "error": "",
         "max_tokens": 0, "embed_note": ""},
    )

    kb_module._build_bg("刷新")

    assert kb_module._kb is old
    assert "OSError" in kb_module._stats["error"]
    assert kb_module._stats["building"] is False
    assert kb_module.generation() == 1


def test_background_build_not_scheduled_twice(monkeypatch):
    started = []

    class _Thread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            started.append(1)

    _restore_module_state(monkeypatch)
    monkeypatch.setattr(kb_module, "threading", SimpleNamespace(Thread=_Thread))
    monkeypatch.setattr(
        kb_module,
        "_stats",
        {"building": True, "chunks": 0, "vectors": 0, "error": "",
         "max_tokens": 0, "embed_note": ""},
    )

    kb_module._build_bg("刷新")

    assert started == []


# ---------- 后台补缺块 ----------


def _fill_kb(monkeypatch, missing=3):
    kb = kb_index.KnowledgeBase()
    kb.local = True
    kb.chunks = []
    kb.vector_missing = missing
    kb._vector = object()
    monkeypatch.setattr(kb_module, "_kb", kb)
    monkeypatch.setattr(kb_module, "_FILL_PAUSE", 0)
    return kb


def test_background_fill_reloads_once_after_batches(monkeypatch):
    """缺块按小批限速补，补完只重新加载一次矩阵并换代，不是每批都重载全库。"""
    kb = _fill_kb(monkeypatch, missing=3)
    monkeypatch.setattr(kb_module, "_generation", 7)
    batches = [2, 1]
    limits = []
    monkeypatch.setattr(
        local_bge, "fill_missing", lambda chunks, limit: limits.append(limit) or batches.pop(0)
    )
    reloads = []
    monkeypatch.setattr(kb, "reload_local_vectors", lambda: reloads.append("reload") or True)

    kb_module._fill_loop(kb)

    assert limits == [local_bge.FILL_LIMIT, local_bge.FILL_LIMIT]
    assert reloads == ["reload"]                   # 只重载一次
    assert kb.vector_missing == 0
    assert kb_module.generation() == 8             # 补完换代一次


def test_background_fill_stops_when_index_replaced(monkeypatch):
    """旧索引被换掉后，补块线程必须停手：不回写旧索引、不换代。"""
    kb = _fill_kb(monkeypatch, missing=2)
    newer = SimpleNamespace(chunks=[])
    monkeypatch.setattr(kb_module, "_kb", newer)
    monkeypatch.setattr(kb_module, "_generation", 2)
    calls = []
    monkeypatch.setattr(
        local_bge, "fill_missing", lambda chunks, limit: calls.append(1) or 1
    )
    reloads = []
    monkeypatch.setattr(kb, "reload_local_vectors", lambda: reloads.append("reload") or True)

    kb_module._fill_loop(kb)

    assert calls == []
    assert reloads == []
    assert kb_module.generation() == 2


def test_fill_thread_not_started_twice(monkeypatch):
    """同一份索引只允许一个补块线程；没有缺块的不起线程。"""
    kb = _fill_kb(monkeypatch, missing=2)
    started = []

    class _Thread:
        def __init__(self, target=None, daemon=None, name=None, args=()):
            self._name = name

        def start(self):
            started.append(self._name)

    monkeypatch.setattr(kb_module, "threading", SimpleNamespace(Thread=_Thread))

    kb_module._start_fill(kb)
    kb_module._start_fill(kb)
    assert started == ["kb-fill"]
    assert kb.begin_fill() is False                 # 已经在补，不能再抢

    healthy = kb_index.KnowledgeBase()
    healthy.local = True
    healthy.chunks = []
    healthy.vector_missing = 0
    healthy._vector = object()
    kb_module._start_fill(healthy)
    assert started == ["kb-fill"]
