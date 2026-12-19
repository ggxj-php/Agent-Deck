"""知识库：对外是 search() / warmup() / stats()。

索引是进程内单例；启动时后台建，运行中每 60 秒检查 knowledge/ 有没有变化，
有变化自动重建（没变的文件走解析缓存，只重新解析改过的文件）。
首次建索引期间 search() 不阻塞，直接返回「正在建索引」；重建期间旧索引继续服务，
新索引组装成功才换（代次 +1），失败则旧索引原封不动。建好但 knowledge/ 是空的时候
明确说「库是空的」，不跟「还没就绪」混在一起。
"""

import hashlib
import os
import threading
import time

from ..config import KB_TOP_K, KNOWLEDGE_DIR
from .index import KnowledgeBase

_kb = None
_kb_fp = ""  # 当前索引对应的 knowledge/ 指纹
_generation = 0  # 进程内索引代次：每换上一份新索引 +1（检索缓存据此失效，见 tools/kb.py）
_lock = threading.Lock()  # 护 _stats 用
_lock_build = threading.Lock()  # 护「换索引 / 代次」用
_stats = {
    "building": False,
    "chunks": 0,
    "vectors": 0,
    "error": "",
    "max_tokens": 0,
    "embed_note": "",
}
_watch_started = False

# 索引还没就绪时 search() 返回的提示。tools/kb.py 认这个前缀、不把它写进查询缓存——
# 否则索引建好后同一个问题还会被缓存里的「正在构建」挡住（结果就一直是「再等等」）。
BUILDING_PROMPT = (
    "知识库索引正在后台构建（首次启动或知识库刚更新），大约 1 分钟后可用，"
    "现在先别重复调用 search_knowledge。"
)


def _fingerprint():
    """knowledge/ 的轻量指纹：只看路径+大小+修改时间，不读内容，很快。"""
    try:
        items = []
        for root, _dirs, files in os.walk(KNOWLEDGE_DIR):
            for name in files:
                full = os.path.join(root, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                items.append(
                    f"{os.path.relpath(full, KNOWLEDGE_DIR)}|{st.st_size}|{int(st.st_mtime)}"
                )
        items.sort()
        return hashlib.sha1("\n".join(items).encode()).hexdigest()
    except OSError:
        return ""


def _build(reason=""):
    """构建一份新索引；成功才换上（旧索引在构建期间继续服务）并 +1 代次。

    失败直接抛给调用方：_kb / _kb_fp / 代次都不动，检索不会出现「正在构建」的空窗。
    """
    global _kb, _kb_fp, _generation
    fp = _fingerprint()
    started = time.time()
    kb = KnowledgeBase()
    kb.build()
    with _lock_build:
        _kb = kb
        _kb_fp = fp
        _generation += 1
    loaded = kb.vector_count()
    tail = f"，向量 {loaded} 块"
    if kb.vector_missing:
        tail += f"（缺 {kb.vector_missing} 块，后台补）"
    print(
        f"[kb] 索引构建完成：{len(kb.chunks)} 块{tail}，用时 {time.time() - started:.1f}s",
        flush=True,
    )
    _start_fill(kb)
    return kb


def _get():
    """拿当前索引；还没有就阻塞建一份（只给后台构建线程用）。"""
    kb = _kb
    if kb is not None:
        return kb
    return _build()


def _build_bg(reason=""):
    """在后台建索引；已经在建就不重复起线程。"""
    with _lock:
        if _stats["building"]:
            return
        _stats["building"] = True
        _stats["error"] = ""

    def run():
        try:
            print(f"[kb] 开始建索引（{reason or '启动预热'}）", flush=True)
            _build(reason)
        except Exception as exc:  # noqa: BLE001
            with _lock:
                _stats["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[kb] 建索引失败：{type(exc).__name__}: {exc}", flush=True)
        finally:
            with _lock:
                _stats["building"] = False

    threading.Thread(target=run, daemon=True, name="kb-build").start()


def _watch():
    """每 60 秒看一次 knowledge/ 有没有变化，变了就后台重建（旧索引继续服务）。"""
    while True:
        time.sleep(60)
        try:
            fp = _fingerprint()
            if fp and fp != _kb_fp:
                print("[kb] 检测到 knowledge/ 有变化，重建索引", flush=True)
                _build_bg("知识库有更新")
        except Exception:  # noqa: BLE001
            pass


# 后台补缺块：每批最多 16 条（跟 local_bge.fill_missing 默认一致），批间歇一下，
# 别把在线查询挤成 503。每条已经立刻落盘，进程被杀也能续。
_FILL_PAUSE = 0.2


def _start_fill(kb):
    """本地向量有缺块就在后台低速补；已在补的、没有缺块的不重复起线程。"""
    if not getattr(kb, "local", False) or kb.vector_missing <= 0 or kb._vector is None:
        return
    if not kb.begin_fill():
        return
    threading.Thread(target=_run_fill, args=(kb,), daemon=True, name="kb-fill").start()


def _run_fill(kb):
    try:
        _fill_loop(kb)
    except Exception:  # noqa: BLE001  补块失败不影响检索，下次重建再补
        pass
    finally:
        kb.end_fill()


def _fill_loop(kb):
    """按小批把缺块补齐；补完只重新加载一次向量矩阵，再 +1 代次让检索缓存失效。

    每批前后都确认当前索引还是不是 kb：后台又换上新索引时旧线程立刻停手，绝不把旧
    索引回写 / 拿旧矩阵换代（避免重建时每 16 条就重新加载一次全库）。
    """
    while _kb is kb:
        added = kb.fill_missing_vectors()
        if added <= 0:               # 0 = 没有可补的了（或 206 不行了），停
            break
        time.sleep(_FILL_PAUSE)
    if _kb is not kb:
        return
    if kb.reload_local_vectors():
        _bump_generation()


def _bump_generation():
    """检索结果缓存按代次失效：向量补齐后 +1，同题重查能拿到语义命中。"""
    global _generation
    with _lock_build:
        _generation += 1


def generation():
    """进程内索引代次：每换上一份新索引就加一。

    检索结果缓存 key 带上它，索引一更新（后台重建完成）旧查询自然失效，不会拿旧索引
    查到的结果回答新索引（见 tools/kb.py 的 _cache_key）。
    """
    return _generation


def warmup():
    """启动预热：后台建索引；之后再起一个变化监听线程。"""
    global _watch_started
    _build_bg("启动预热")
    if not _watch_started:
        _watch_started = True
        threading.Thread(target=_watch, daemon=True, name="kb-watch").start()


def stats():
    with _lock:
        data = dict(_stats)
    kb = _kb
    data["fingerprint"] = _kb_fp[:12]
    data["generation"] = _generation
    data["chunks"] = len(kb.chunks) if kb is not None else data.get("chunks", 0)
    data["ready"] = kb is not None
    if kb is not None:
        try:
            # 真正加载上的向量块数（不含缺失）：上线后一眼看出本地向量到底有没有生效
            data["vectors"] = kb.vector_count()
        except Exception:  # noqa: BLE001
            data["vectors"] = 0
        try:
            data["progress"] = kb.progress_snapshot()
        except Exception:  # noqa: BLE001
            pass
        if getattr(kb, "vector_error", ""):
            data["error"] = kb.vector_error
    return data


def relevant(query, top_k=3):
    """知识库里是否真的有相关内容（给路由 / 预注入判断用）。

    索引还没就绪时返回 None（不确定），调用方别据此强行判「有」或「没有」；索引已经
    建好、只是库是空的，那是确定的 False（没有相关内容）。
    """
    kb = _kb
    if kb is None:
        return None
    if not kb.chunks:
        return False
    try:
        return bool(kb.search(query, top_k))
    except Exception as exc:  # noqa: BLE001
        print(f"[kb] relevant check failed: {type(exc).__name__}: {exc}", flush=True)
        return None


def search_scored(query, top_k=KB_TOP_K):
    """返回 [(score, chunk), ...]；给需要按相关性决定是否注入的调用方用。"""
    kb = _kb
    if kb is None:
        _build_bg("首次检索")
        return []
    if not kb.chunks:
        return []
    return kb.search(query, top_k)


def search(query, top_k=KB_TOP_K):
    """检索知识库，返回拼好的原文片段（带出处），供模型直接阅读。"""
    kb = _kb
    if kb is None:
        _build_bg("首次检索")
        return BUILDING_PROMPT
    if not kb.chunks:
        # 建完了但 knowledge/ 里没文档：说「空库」而不是「正在建」，别让人以为再等等就有。
        return (
            f"知识库里没找到和「{query}」相关的内容：knowledge/ 目录里没有可用文档"
            "（知识库是空的）。"
        )

    hits = kb.search(query, top_k)
    if not hits:
        return f"知识库里没找到和「{query}」相关的内容。"

    blocks = []
    for _score, chunk in hits:
        page = f" 第 {chunk['page']} 页" if chunk.get("page") else ""
        blocks.append(f"【{chunk['source']}{page}】\n{chunk['text']}")
    return "\n\n".join(blocks)
