"""知识库：对外是 search() / warmup() / stats()。

索引是进程内单例；启动时后台建，运行中每 60 秒检查 knowledge/ 有没有变化，
有变化自动重建（没变的文件走解析缓存，只重新解析改过的文件）。
建索引期间 search() 不阻塞，直接返回「正在建索引」；建好但 knowledge/ 是空的时候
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
_lock_build = threading.Lock()  # 护「建库」用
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


def _get():
    """懒加载索引单例（阻塞版，只给后台构建线程用）。"""
    global _kb, _kb_fp, _generation
    kb = _kb
    if kb is not None:
        return kb
    with _lock_build:
        if _kb is None:
            fp = _fingerprint()
            started = time.time()
            kb = KnowledgeBase()
            kb.build()
            _kb = kb
            _kb_fp = fp
            _generation += 1
            print(
                f"[kb] 索引构建完成：{len(kb.chunks)} 块，用时 {time.time() - started:.1f}s",
                flush=True,
            )
    return _kb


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
            _get()
        except Exception as exc:  # noqa: BLE001
            with _lock:
                _stats["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[kb] 建索引失败：{type(exc).__name__}: {exc}", flush=True)
        finally:
            with _lock:
                _stats["building"] = False

    threading.Thread(target=run, daemon=True, name="kb-build").start()


def _watch():
    """每 60 秒看一次 knowledge/ 有没有变化，变了就重建。"""
    global _kb
    last = _kb_fp
    while True:
        time.sleep(60)
        try:
            fp = _fingerprint()
            if fp and fp != last and _kb is not None:
                print("[kb] 检测到 knowledge/ 有变化，重建索引", flush=True)
                _kb = None
                last = fp
                _build_bg("知识库有更新")
            elif fp != last:
                last = fp
        except Exception:  # noqa: BLE001
            pass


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
