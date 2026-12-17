"""技能预路由：按技能声明的触发词、附件类型和优先级统一打分。

路由规则不放代码里，放 workspace/skills/routes.json：
  {"技能名": {"triggers": [...], "file_types": [".pdf", ...], "priority": 60}}
这样新增/调整技能只改配置，不需要在 router 里写 if/else。
"""
import json
import os
import re

from . import skills
from .config import PROJECT_ROOT

ROUTES_PATH = os.path.join(PROJECT_ROOT, "workspace", "skills", "routes.json")
MAX_SKILL_CHARS = 14000

# 只从附件标记里取扩展名，例如 uploads/abc.pdf；不做“pdf 就一定是 PDF 技能”的硬编码。
_ATTACH_RE = re.compile(r"uploads/[^\s（）\]]+?(\.[A-Za-z0-9]{1,8})(?=[\s（），,;；\]])", re.IGNORECASE)

_NEGATIONS = ("未涉及", "没有涉及", "不涉及", "未出现", "没有出现",
              "无关", "不是", "并非", "不含", "不包括", "未包含", "无需", "不用")

_ROUTE_CACHE = {"mtime": None, "routes": {}}


def _trigger_hits(text, words):
    """子串命中，但跳过“未涉及/没有出现”等否定语境。"""
    hits = []
    for word in words:
        w = str(word).casefold()
        pos = text.find(w)
        while pos >= 0:
            left = text[max(0, pos - 18):pos]
            right = text[pos + len(w):pos + len(w) + 4]
            if not any(neg in left or neg in right for neg in _NEGATIONS):
                hits.append(str(word))
                break
            pos = text.find(w, pos + 1)
    return hits


def _enabled_names():
    return {item["name"] for item in skills.enabled_skills()}


def _load_routes():
    try:
        mtime = os.path.getmtime(ROUTES_PATH)
    except OSError:
        return {}
    if _ROUTE_CACHE["mtime"] == mtime:
        return _ROUTE_CACHE["routes"]
    try:
        with open(ROUTES_PATH, encoding="utf-8") as fp:
            data = json.load(fp)
        routes = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        routes = {}
    _ROUTE_CACHE.update({"mtime": mtime, "routes": routes})
    return routes


def _attached_suffixes(text):
    return {m.group(1).casefold() for m in _ATTACH_RE.finditer(str(text or ""))}


def _score(route, text, suffixes):
    """返回 (score, hits, file_hit)。没有命中返回 (0, [], False)。"""
    hits = _trigger_hits(text, route.get("triggers") or [])
    file_hit = any(str(ext).casefold() in suffixes for ext in route.get("file_types") or [])
    if not hits and not file_hit:
        return 0, [], False
    score = 0
    if file_hit:
        # 附件真实类型优先于正文里偶然出现的其他技能名。
        score += 100
    if hits:
        score += len(hits) * 10 + max(len(h) for h in hits)
    try:
        score += int(route.get("priority") or 0)
    except (TypeError, ValueError):
        pass
    return score, hits, file_hit


def _load(name, hits, score, file_hit):
    try:
        _name, text, _path = skills.load(name)
    except Exception as exc:  # noqa: BLE001
        print(f"[skill-router] 加载 {name} 失败：{exc}", flush=True)
        return None
    text = text or ""
    clipped = len(text) > MAX_SKILL_CHARS
    if clipped:
        text = text[:MAX_SKILL_CHARS]
    print(f"[skill-router] matched={name} score={score} file={file_hit} "
          f"hits={hits} clipped={clipped}", flush=True)
    return {"name": name, "text": text, "hits": hits, "clipped": clipped}


def match(text):
    """兼容旧调用：返回 (技能名, 命中词, 命中数)；没有匹配返回 None。"""
    routes = _load_routes()
    enabled = _enabled_names()
    text = str(text or "").casefold()
    suffixes = _attached_suffixes(text)
    best = None
    for name, route in routes.items():
        if name not in enabled or not isinstance(route, dict):
            continue
        score, hits, file_hit = _score(route, text, suffixes)
        if not score:
            continue
        if best is None or score > best[0]:
            best = (score, name, hits, file_hit)
    if best is None:
        return None
    return best[1], best[2], len(best[2])


def route(user_input):
    """给 core 用：按声明式规则加载技能；命中返回 {name,text,hits,clipped}。"""
    raw = str(user_input or "")
    if "别用技能" in raw:
        return None
    routes = _load_routes()
    enabled = _enabled_names()
    text = raw.casefold()
    suffixes = _attached_suffixes(text)
    best = None
    for name, rule in routes.items():
        if name not in enabled or not isinstance(rule, dict):
            continue
        score, hits, file_hit = _score(rule, text, suffixes)
        if not score:
            continue
        if best is None or score > best[0]:
            best = (score, name, hits, file_hit)
    if best is None:
        return None
    score, name, hits, file_hit = best
    return _load(name, hits, score, file_hit)
