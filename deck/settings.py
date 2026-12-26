"""后台能改的运行配置：模型、接口地址、API Key、上下文上限、系统提示词。

项目根目录下的 admin.json 当覆盖层，没配的项就回落到 config.py / .env 的默认值。
改完立刻生效不用重启——llm.py 每次请求都来问一次当前值（系统提示词是开会话时问一次）。

聊天和图片是两套独立的连接：可以聊天用 GLM、发图用 DeepSeek，模型名、key、
接口地址各配各的，互不影响；某一套没配就回落到 config.py / .env 给它那套的默认值
（老版本只有一个 api_key，读进来当成聊天那套）。

这个文件里存着明文 key，所以已经写进 .gitignore 了，千万别提交。
"""
import json
import os
import threading
from urllib.parse import urlsplit

from .config import (
    API_KEY,
    BASE_URL,
    CONTEXT_LIMIT,
    EMBED_API_KEY,
    EMBED_BASE_URL,
    EMBED_MAX_TOKENS,
    EMBED_MODEL,
    MEMORY_VECTOR_API_KEY,
    MEMORY_VECTOR_BASE_URL,
    MEMORY_VECTOR_DIM,
    MEMORY_VECTOR_MODEL,
    MODEL,
    PROJECT_ROOT,
    SEARCH_TRANSLATE_MODEL,
    SYSTEM_PROMPT,
    TRANSLATE_API_KEY,
    TRANSLATE_BASE_URL,
    VIDEO_BASE_URL,
    VIDEO_TOKEN,
    VISION_API_KEY,
    VISION_BASE_URL,
    VISION_MODEL,
)

SETTINGS_PATH = os.path.join(PROJECT_ROOT, "admin.json")

# 历史模型列表最多留这么多条，免得越攒越长
HISTORY_LIMIT = 30

# 「检查更新」从哪拉：gitee（默认，国内服务器连得上）/ github
UPDATE_REMOTES = ("gitee", "github")
DEFAULT_UPDATE_REMOTE = "gitee"

_lock = threading.Lock()
_cache = None


def _load():
    """读文件。文件不存在 / 坏了就当没配过，绝不让后台把服务搞挂。"""
    global _cache
    if _cache is not None:
        return _cache
    raw = {}
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as fp:
            loaded = json.load(fp)
        if isinstance(loaded, dict):
            raw = loaded
    except (OSError, ValueError):
        raw = {}

    history = raw.get("model_history")
    _cache = {
        # 老版本只存了一个 api_key，当成聊天那套读
        "chat_key": str(raw.get("chat_key") or raw.get("api_key") or ""),
        "vision_key": str(raw.get("vision_key") or ""),
        "chat_base": str(raw.get("chat_base") or ""),
        "vision_base": str(raw.get("vision_base") or ""),
        "translate_base": str(raw.get("translate_base") or ""),
        "translate_key": str(raw.get("translate_key") or ""),
        "embed_key": str(raw.get("embed_key") or ""),
        "embed_base": str(raw.get("embed_base") or ""),
        "embed_model": str(raw.get("embed_model") or ""),
        # 向量模型单条输入上限（token）。0 / 缺省 = 自动探测
        "embed_max_tokens": raw.get("embed_max_tokens") or 0,
        "model": str(raw.get("model") or ""),
        "vision_model": str(raw.get("vision_model") or ""),
        # 主聊天模型是否直接支持图片输入。None = 没显式配，按“聊天/视觉模型相同”自动判断
        "chat_multimodal": raw.get("chat_multimodal"),
        "translate_model": str(raw.get("translate_model") or ""),
        # 视频生成服务（另一台服务器）。地址和令牌都算秘密的一部分，只存本地
        "video_base": str(raw.get("video_base") or ""),
        "video_token": str(raw.get("video_token") or ""),
        "update_remote": str(raw.get("update_remote") or ""),
        # 向量那一路的总开关：True / False；没设过就是 None（= 按「配齐了没」自动判断）
        "embed_enabled": raw.get("embed_enabled"),
        # 向量后端选择：local（本机向量服务）/ remote（远程云端模型）；
        # 空 = 没选过，有本机向量库配置就优先本机，否则走远程
        "embed_backend": str(raw.get("embed_backend") or ""),
        # 长期记忆：功能总开关 + 语义向量接口（任何 OpenAI 兼容 /embeddings 都行）
        # 开关 None = 没设过（默认开启，用户可以自己开）；False = 全站关闭
        "memory_feature": raw.get("memory_feature"),
        "memory_model": str(raw.get("memory_model") or ""),
        "memory_base": str(raw.get("memory_base") or ""),
        "memory_key": str(raw.get("memory_key") or ""),
        # 后台 Key 绑定的接口地址；空 = 来源不清晰（老配置），不盲用
        "memory_key_base": str(raw.get("memory_key_base") or ""),
        # 显式清过 Key：之后不再回退环境变量 / BGE_TOKEN
        "memory_key_cleared": bool(raw.get("memory_key_cleared")),
        "memory_dim": raw.get("memory_dim") or 0,
        # 语义向量开关：None / True = 启用；False = 仅关键词模式
        "memory_semantic": raw.get("memory_semantic"),
        # 独立记忆分析模型（长期记忆后台任务用的 LLM，跟上面的向量模型是两套）：
        # 默认模型 + 复用聊天地址 / Key；模型、地址、思考可单独覆盖，Key 绑定保存时的地址
        "memory_llm_model": str(raw.get("memory_llm_model") or ""),
        "memory_llm_base": str(raw.get("memory_llm_base") or ""),
        "memory_llm_key": str(raw.get("memory_llm_key") or ""),
        "memory_llm_key_base": str(raw.get("memory_llm_key_base") or ""),
        "memory_llm_thinking": (
            raw.get("memory_llm_thinking")
            if isinstance(raw.get("memory_llm_thinking"), bool)
            else None
        ),
        # 后台改过的系统提示词（人设）。空串 = 没改过，用 config.py 里内置的那份
        "prompt": str(raw.get("prompt") or ""),
        # 当前用的人设 id（见 persona.py）。空 = 用默认人设
        "persona": str(raw.get("persona") or ""),
        # 共享约束提示词（所有身份卡共用）。空 = 用 config.CORE_PROMPT
        "core_prompt": str(raw.get("core_prompt") or ""),
        # 开启的工具分组；None = 没配过（= 全开）
        "tool_groups": (raw.get("tool_groups")
                        if isinstance(raw.get("tool_groups"), list) else None),
        "context_limit": raw.get("context_limit") or 0,
        "model_history": [m for m in history if isinstance(m, str)] if isinstance(history, list) else [],
        "premium_base": str(raw.get("premium_base") or "https://api.deepseek.com").rstrip("/"),
        "premium_key": str(raw.get("premium_key") or ""),
    }
    return _cache


def _write(data):
    """先写临时文件再替换，避免写一半断电留下半截 JSON。

    临时文件一开始就用 0600 建，别先建再 chmod——那中间会有一段窗口期，含明文 key
    的临时文件是 0644，别的用户能读到。（Windows 上本来就认不了这个权限位。）
    替换成功后整份新缓存直接顶替旧缓存，读侧不会看到改了一半的配置。
    """
    global _cache
    tmp = SETTINGS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)
    _cache = data


# ---------- 共享约束 ----------

def core_prompt():
    """共享约束提示词：后台改过就用改过的，否则用 config.py 内置那份。"""
    return _load()["core_prompt"]


def set_core_prompt(text):
    text = (text or "").strip()
    if len(text) > PROMPT_LIMIT:
        raise ValueError(f"太长了，最多 {PROMPT_LIMIT} 个字")
    with _lock:
        data = _load()
        data["core_prompt"] = text
        _write(data)
    return text


# ---------- 工具分组 ----------

def tool_groups():
    """后台开启的工具分组；没配过返回 None（= 全开）。"""
    return _load()["tool_groups"]


def set_tool_groups(groups):
    """存工具分组开关。传 None / 空列表 = 全关。"""
    with _lock:
        data = _load()
        data["tool_groups"] = [str(g) for g in (groups or [])]
        _write(data)


# ---------- 人设 ----------

def persona_id():
    """当前用的人设 id（没配过就是空串）。"""
    return _load()["persona"]


def set_persona(pid):
    """切人设。_load() 返回的就是缓存本身，改完写盘即可。"""
    with _lock:
        data = _load()
        data["persona"] = (pid or "").strip().lower()
        _write(data)


# ---------- 模型 ----------

def chat_model():
    """平时聊天用的模型。"""
    return _load()["model"] or MODEL


def vision_model():
    """发图片时用的模型。"""
    return _load()["vision_model"] or VISION_MODEL


def model_for(vision):
    """有图片就走图片模型，纯文字走聊天模型，两个都在后台单独配。"""
    return vision_model() if vision else chat_model()


def chat_supports_image():
    """主聊天模型能不能直接看图。

    优先认 admin.json 的 chat_multimodal / 环境变量 CHAT_MULTIMODAL；
    没显式配时，只有聊天模型和视觉模型是同一个才认为支持（同一模型通常就是
    配了多模态的那个）。不靠模型名猜，避免把纯文本模型当多模态。
    """
    configured = _load().get("chat_multimodal")
    if isinstance(configured, bool):
        return configured
    env = (os.environ.get("CHAT_MULTIMODAL") or "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return bool(chat_model().strip()) and chat_model().strip() == vision_model().strip()


def translate_model():
    """检索前把中文问题翻成英文关键词用的模型。

    留空就回落到聊天那个模型——只做一件小事，不值得为它非配不可。
    """
    return _load()["translate_model"] or SEARCH_TRANSLATE_MODEL


def model_history():
    """用过的模型，新的在前，后台拿它当候选列表。"""
    return list(_load()["model_history"])


def remember_model(name):
    """记下这次真正用到的模型。已经记过就不重复写盘。"""
    name = (name or "").strip()
    if not name:
        return
    with _lock:
        data = _load()
        if name in data["model_history"]:
            return
        data["model_history"].insert(0, name)
        del data["model_history"][HISTORY_LIMIT:]
        _write(data)


def update_models(model, vision, translate):
    """存三个模型名，顺手记进历史列表。

    translate（检索翻译用的模型）允许留空，那就跟着聊天模型走。
    """
    model = (model or "").strip()
    vision = (vision or "").strip()
    translate = (translate or "").strip()
    with _lock:
        data = _load()
        data["model"] = model
        data["vision_model"] = vision
        data["translate_model"] = translate
        for name in (model, vision, translate):
            if name and name not in data["model_history"]:
                data["model_history"].insert(0, name)
        del data["model_history"][HISTORY_LIMIT:]
        _write(data)


# ---------- Key ----------

def premium_base():
    """DeepSeek 官方付费 Search/Fetch 的 base（后台可改）。"""
    return _load()["premium_base"] or "https://api.deepseek.com"


def premium_key():
    return _load()["premium_key"]


def set_premium(base="", key=""):
    with _lock:
        data = _load()
        if base:
            data["premium_base"] = base.strip().rstrip("/")
        if key:
            data["premium_key"] = key.strip()
        _write(data)


# ---------- 视频生成服务 ----------

def video_base():
    """视频渲染服务的地址（后台可改）。"""
    return _load()["video_base"] or VIDEO_BASE_URL


def video_token():
    """视频渲染服务的令牌。"""
    return _load()["video_token"] or VIDEO_TOKEN


def video_token_source():
    """令牌哪来的，后台拿来提示：admin（后台配的）/ env（.env 里的）。"""
    return "admin" if _load()["video_token"] else "env"


def set_video(base="", token=""):
    """改视频服务的地址 / 令牌。留空表示「这项不改」。

    地址往往带端口，是个内网直连地址，同样按秘密处理：只写后台页面，也不回显。
    """
    with _lock:
        data = _load()
        if base:
            data["video_base"] = base.strip().rstrip("/")
        if token:
            data["video_token"] = token.strip()
        _write(data)


def chat_key():
    """聊天那套的 key：后台配过就用后台的，否则用 .env 里的。"""
    return _load()["chat_key"] or API_KEY


def vision_key():
    """图片那套的 key。没单独配就用 .env / config.py 里给图片那套配的默认值。"""
    return _load()["vision_key"] or VISION_API_KEY


def key_for(vision=False):
    return vision_key() if vision else chat_key()


def key_source(vision=False):
    """key 是哪来的，后台拿来提示用：admin（后台配的）/ env（.env 里的）。"""
    return "admin" if _load()["vision_key" if vision else "chat_key"] else "env"


# ---------- 接口地址 ----------

def chat_base_url():
    """聊天那套的接口地址。"""
    return _load()["chat_base"] or BASE_URL


def vision_base_url():
    """图片那套的接口地址。没单独配就用 config.py 给图片那套配的默认值。"""
    return _load()["vision_base"] or VISION_BASE_URL


def base_url_for(vision=False):
    return vision_base_url() if vision else chat_base_url()


def base_source(vision=False):
    """接口地址是哪来的，后台拿来提示用：admin（后台配的）/ default（config.py 里的）。"""
    return "admin" if _load()["vision_base" if vision else "chat_base"] else "default"


# ---------- 检索翻译那一路的连接 ----------
# 「查知识库之前把中文问题翻成英文关键词」用的（见 kb/translate.py）。默认跟聊天那套
# 共用地址和 key，单独配是为了让它走另一家，或者本机跑的小模型（那样不花钱、也不怕限流）。

def translate_base_url():
    """翻译那一路的接口地址。没单独配就跟聊天那套一样。"""
    return _load()["translate_base"] or TRANSLATE_BASE_URL or chat_base_url()


def translate_key():
    """翻译那一路的 key。没单独配就跟聊天那套一样。"""
    return _load()["translate_key"] or TRANSLATE_API_KEY or chat_key()


def translate_own_base():
    """地址是不是单独配过（后台拿来提示用）。"""
    return "admin" if _load()["translate_base"] else ("env" if TRANSLATE_BASE_URL else "chat")


def translate_own_key():
    """key 是不是单独配过。"""
    return "admin" if _load()["translate_key"] else ("env" if TRANSLATE_API_KEY else "chat")


def update_keys(chat_key_new, vision_key_new, chat_base, vision_base,
                translate_key_new="", translate_base=""):
    """换 key / 换接口地址。

    每一项留空就表示「这项不改」——这样只想换聊天 key 的时候，不用把图片那套
    重新填一遍。

    换聊天接口地址时，独立记忆分析模型若仍在「复用聊天接口」模式下，原本绑在旧
    聊天地址上的独立 Key 会立即作废：既不会跟着去新地址，也不会在地址改回来时复活。
    """
    with _lock:
        data = _load()
        old_chat_base = _memory_model_chat_base(data)
        if chat_key_new:
            data["chat_key"] = chat_key_new
        if vision_key_new:
            data["vision_key"] = vision_key_new
        if chat_base:
            data["chat_base"] = chat_base
        if vision_base:
            data["vision_base"] = vision_base
        if translate_key_new:
            data["translate_key"] = translate_key_new
        if translate_base:
            data["translate_base"] = translate_base
        new_chat_base = _memory_model_chat_base(data)
        if (
            new_chat_base
            and new_chat_base != old_chat_base
            and not _clean_memory_model_base(data.get("memory_llm_base") or "")
        ):
            # 复用聊天接口时，独立 Key 只属于保存时的那个聊天地址；聊天地址变了就作废
            bound = _clean_memory_model_base(data.get("memory_llm_key_base") or "")
            if bound and bound != new_chat_base:
                data["memory_llm_key"] = ""
                data["memory_llm_key_base"] = ""
        _write(data)


# ---------- 向量检索（embedding）----------
# 知识库检索的第二路，见 kb/embed.py。这里只管存，用不用得上由 embed.enabled() 判断。

def embed_model():
    """知识库检索用的向量模型。"""
    return _load()["embed_model"] or EMBED_MODEL


def embed_base_url():
    """向量模型的接口地址（任何 OpenAI 兼容的 /embeddings 都行）。"""
    return _load()["embed_base"] or EMBED_BASE_URL


def embed_key():
    """向量模型的 key。"""
    return _load()["embed_key"] or EMBED_API_KEY


def embed_key_source():
    """key 哪来的，后台拿来提示：admin（后台配的）/ env（.env 里的）。"""
    return "admin" if _load()["embed_key"] else "env"


def embed_base_source():
    return "admin" if _load()["embed_base"] else "default"


def embed_switch():
    """向量那一路的总开关：True 开 / False 关 / None 没设过。

    None 表示「跟着配置走」——模型、地址、key 三样配齐了就算启用（老版本的行为）。
    """
    value = _load()["embed_enabled"]
    return value if isinstance(value, bool) else None


EMBED_BACKENDS = ("local", "remote")


def embed_backend_pref():
    """用户选定的向量后端：local / remote；空串 = 没选过（按环境自动选）。"""
    value = _load()["embed_backend"]
    return value if value in EMBED_BACKENDS else ""


def set_embed_backend(name):
    """保存向量后端选择。切换后端要重启服务并重建索引才生效。"""
    value = (name or "").strip().lower()
    if value not in EMBED_BACKENDS:
        raise ValueError("向量后端只能是 local 或 remote")
    with _lock:
        data = _load()
        data["embed_backend"] = value
        _write(data)


def embed_local_available():
    """本机向量服务是否配置了独立向量库（环境变量 TAFFY_KB_BGE_DB）。"""
    return bool(os.environ.get("TAFFY_KB_BGE_DB", "").strip())


def embed_backend():
    """实际选用的向量后端：local / remote。

    后台显式选过就按选择走（这样以后能直接切到云端模型）；没选过时，配置了
    本机向量库就优先本机，否则走远程。真正的连接是否可用还要看 active / embed_on。
    """
    pref = embed_backend_pref()
    if pref:
        return pref
    return "local" if embed_local_available() else "remote"


def embed_on():
    """向量那一路现在到底用不用：开关关了就不用；开关开着/没设过，还得三样配齐才行。"""
    if not (embed_model() and embed_base_url() and embed_key()):
        return False
    switch = embed_switch()
    return True if switch is None else switch


def set_embed_enabled(value):
    """拨总开关。存下来即可，索引要重启才重建（见 kb/index.py）。"""
    with _lock:
        data = _load()
        data["embed_enabled"] = bool(value)
        _write(data)


def update_embed(model, base_url, key):
    """改向量模型 / 地址 / key。留空表示「这项不改」。"""
    with _lock:
        data = _load()
        if model:
            data["embed_model"] = model
        if base_url:
            data["embed_base"] = base_url
        if key:
            data["embed_key"] = key
        _write(data)


def embed_max_tokens():
    """向量模型单条输入的上限（token）。0 = 自动探测，见 kb/embed.py。"""
    try:
        value = int(_load()["embed_max_tokens"])
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else EMBED_MAX_TOKENS


def set_embed_max_tokens(value):
    """存这个上限。0 / 负数 = 回到「自动探测」。改完要重建索引才生效。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return
    with _lock:
        data = _load()
        data["embed_max_tokens"] = value if value > 0 else 0
        _write(data)


# ---------- 长期记忆 ----------
# 记忆的语义那一路同样是 OpenAI 兼容的 /embeddings：自建服务、内网服务、云端模型都行。
# 后台「长期记忆」页可改，改完立刻生效（记忆是逐条算向量，不用重建索引）。
#
# 凭据只跟确定的接口地址走：换地址不带走旧 Key、同地址留空保留、显式清空不回退环境；
# 每次读取都从同一份 _load() 快照算出全部字段，避免并发更新拼出「新地址 + 旧 Key」。

MEMORY_DEFAULT_MODEL = "bge-small-zh-v1.5"
MEMORY_DEFAULT_BASE_URL = "http://127.0.0.1:18765/v1"
MEMORY_DEFAULT_DIM = 512


def validate_memory_base(value):
    """校验并规范记忆向量 base 地址；空串表示未配置。

    拒绝带用户名 / 密码、query、fragment、没有主机或非 http(s) 的地址：这些轻则
    把秘密写进后台状态 / 向量身份，重则让请求打到意外的主机。调用方需处理 ValueError。
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    if any(char.isspace() for char in raw):
        raise ValueError("记忆向量接口地址不能包含空白字符")
    if "?" in raw or "#" in raw:
        raise ValueError("记忆向量接口地址不能带 query 或 fragment")
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("记忆向量接口地址格式不正确") from exc
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("记忆向量接口地址要以 http:// 或 https:// 开头，并带主机名")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("记忆向量接口地址不能包含用户名或密码")
    base = raw.rstrip("/")
    if base.casefold().endswith("/embeddings"):
        base = base[: -len("/embeddings")].rstrip("/")
    return base


def _clean_memory_base(value):
    """读取历史 / 环境配置时的安全规范化：非法地址一律当空，不把秘密带进状态或身份。"""
    try:
        return validate_memory_base(value)
    except ValueError:
        return ""


def memory_vector_state():
    """一次读盘得到长期记忆当前生效的完整配置（含 Key，只给内部调用方用）。

    模型、地址、Key 来源、维度、功能开关都来自同一次 _load() 快照，不会出现
    「地址已经是新的、Key 还是旧的」这种混搭。Key 的归属规则：
      · 后台 Key 只属于保存它时的地址（memory_key_base），地址不符就不用；
      · 老配置里没有 memory_key_base 的 Key 来源不清晰，同样不用；
      · MEMORY_VECTOR_API_KEY 只给环境配置的地址；BGE_TOKEN 只给原默认本机服务；
      · 显式清空后（memory_key_cleared）不再回退任何环境 Key。
    """
    data = _load()
    model = data.get("memory_model") or MEMORY_VECTOR_MODEL or MEMORY_DEFAULT_MODEL
    # 后台或环境一旦给了地址，就只认它：非法地址按空处理（不悄悄回退到默认服务）。
    raw_base = str(data.get("memory_base") or "").strip() or str(
        MEMORY_VECTOR_BASE_URL or MEMORY_DEFAULT_BASE_URL
    ).strip()
    base = _clean_memory_base(raw_base)
    default_base = _clean_memory_base(MEMORY_DEFAULT_BASE_URL)
    local = bool(base) and base == default_base

    cleared = bool(data.get("memory_key_cleared"))
    admin_key = str(data.get("memory_key") or "")
    admin_key_base = _clean_memory_base(data.get("memory_key_base") or "")

    key = ""
    key_source = ""
    if not cleared:
        if base and admin_key and admin_key_base and admin_key_base == base:
            key, key_source = admin_key, "admin"
        else:
            env_base = _clean_memory_base(
                MEMORY_VECTOR_BASE_URL or MEMORY_DEFAULT_BASE_URL
            )
            bge_token = os.environ.get("BGE_TOKEN", "").strip()
            if base and MEMORY_VECTOR_API_KEY and env_base == base:
                key, key_source = MEMORY_VECTOR_API_KEY, "env"
            elif base and base == default_base and bge_token:
                key, key_source = bge_token, "env"

    try:
        dimension = int(data.get("memory_dim") or 0)
    except (TypeError, ValueError):
        dimension = 0
    if dimension <= 0:
        dimension = MEMORY_VECTOR_DIM if MEMORY_VECTOR_DIM > 0 else MEMORY_DEFAULT_DIM

    return {
        "feature_enabled": data.get("memory_feature") is not False,
        "semantic_enabled": data.get("memory_semantic") is not False,
        "model": model,
        "base": base,
        "base_url": base,
        "url": f"{base}/embeddings" if base else "",
        "key": key,
        "key_source": key_source,
        "dimension": dimension,
        "local": local,
        # 默认本机服务没有 Key 就不发请求；其他 OpenAI 兼容服务允许不带 Key。
        "configured": bool(model and base and (key or not local)),
    }


def memory_feature_enabled():
    """全站是否允许用户开启自动记忆。没设过 = 允许（用户自己决定开不开）。"""
    return _load().get("memory_feature") is not False


def set_memory_feature_enabled(value):
    """全站总开关。关掉后用户不能开启、也不会召回/写入；已有数据保留。"""
    with _lock:
        data = dict(_load())
        data["memory_feature"] = bool(value)
        _write_memory_switch(data)


def _write_memory_switch(data):
    # 先关闭再撤销；若清理失败，保持停用，重新开启前再次清理。
    from . import memory_records
    was_enabled = memory_feature_enabled()
    if not was_enabled and data.get('memory_feature') is not False:
        memory_records.revoke_all()
    _write(data)
    if data.get('memory_feature') is False:
        memory_records.revoke_all()


def memory_vector_enabled():
    """语义向量是否启用；False = 仅关键词模式（召回 / 保存 / 编辑都不发向量请求）。"""
    return _load().get("memory_semantic") is not False


def set_memory_vector_enabled(value):
    """只关语义向量、保留关键词召回；已有文本与向量数据都保留。"""
    with _lock:
        data = dict(_load())
        data["memory_semantic"] = bool(value)
        _write(data)


def memory_vector_model():
    """记忆向量模型名。"""
    return memory_vector_state()["model"]


def memory_vector_base_url():
    """记忆向量接口的 base 地址（不带 /embeddings）。"""
    return memory_vector_state()["base_url"]


def memory_vector_key():
    """记忆向量接口当前生效的 key（绑定当前地址）；空 = 不带 Authorization。"""
    return memory_vector_state()["key"]


def memory_vector_key_source():
    """key 哪来的：admin（后台配的）/ env（.env 里的）/ 空（没配）。"""
    return memory_vector_state()["key_source"]


def memory_vector_dim():
    """记忆向量的维度。要和实际接口返回的维度一致，否则那条记忆只按关键词算。"""
    return memory_vector_state()["dimension"]


def memory_vector_configured():
    """语义向量这一路当前是否真的可用（模型 + 地址，本机默认服务还必须有 Key）。"""
    return memory_vector_state()["configured"]


def update_memory_vector(
    model,
    base_url,
    key,
    dimension,
    clear_key=False,
    feature_enabled=None,
    semantic_enabled=None,
):
    """改记忆配置。留空表示「这项不改」；dimension 传 0 表示不改。

    整次更新在同一个锁里完成：复制缓存 → 应用全部改动 → 一次写盘并替换缓存，
    所以后台一次保存不会出现「开关已开、地址还是旧的」的中间状态。

    凭据只属于确定的接口地址：
      · 同地址留空 Key = 保留原 Key；只改模型 / 维度不影响 Key；
      · 换地址（协议 / 主机 / 端口 / 路径任一变化）= 旧后台 Key 立即作废、不跟过去；
      · 这次同时给了新 Key = 绑定到新地址；
      · clear_key=True = 显式清空并记下标记，之后不回退环境 / BGE_TOKEN。
      · feature_enabled / semantic_enabled 传 None 表示不改，传 bool 表示同时更新。
    """
    model = (model or "").strip()
    base_url = validate_memory_base(base_url)
    key = (key or "").strip()
    if clear_key and key:
        raise ValueError("清除 Key 和填写新 Key 不能同时进行")
    if dimension:
        try:
            dimension = int(dimension)
        except (TypeError, ValueError) as exc:
            raise ValueError("向量维度必须是整数") from exc
    else:
        dimension = 0
    with _lock:
        data = dict(_load())
        old_raw = str(data.get("memory_base") or "").strip() or str(
            MEMORY_VECTOR_BASE_URL or MEMORY_DEFAULT_BASE_URL
        ).strip()
        old_base = _clean_memory_base(old_raw)
        if feature_enabled is not None:
            data["memory_feature"] = bool(feature_enabled)
        if semantic_enabled is not None:
            data["memory_semantic"] = bool(semantic_enabled)
        if base_url:
            data["memory_base"] = base_url
        new_base = base_url or old_base
        if key:
            data["memory_key"] = key
            data["memory_key_base"] = new_base
            data["memory_key_cleared"] = False
        elif clear_key:
            data["memory_key"] = ""
            data["memory_key_base"] = ""
            data["memory_key_cleared"] = True
        elif base_url and new_base != old_base:
            # 换了接口：旧 Key 只属于旧接口，不能留给新接口
            data["memory_key"] = ""
            data["memory_key_base"] = ""
        if model:
            data["memory_model"] = model
        if dimension:
            data["memory_dim"] = dimension
        _write_memory_switch(data)


# ---------- 独立记忆分析模型 ----------
# 长期记忆的自动提取 / 日记 / 周反思由独立模型完成（不是聊天主模型，也不是上面的向量模型）。
# 默认固定用 deepseek-v4.1-flash，复用聊天接口地址和聊天 Key，关闭思考；管理员可在后台
# 单独改模型 / 接口地址 / Key / 思考。安全规则（改代码时别松掉）：
#   · 自定义接口地址绝不回退聊天 Key（没设独立 Key 就不带 Authorization 发请求）；
#   · 独立 Key 只属于保存时的生效地址：换地址（含自定义 <-> 复用切换）旧 Key 立即作废；
#   · 复用聊天接口时设置独立 Key，之后聊天地址变动，旧独立 Key 不会跟去新地址；
#   · 任何后台状态 / 报错 / 日志都不回显 Key 原文。
# 前端只拿 memory_model_state() 里的非秘密字段（见 web/admin.py），Key 只给内部调用方。

MEMORY_MODEL_DEFAULT = "deepseek-v4.1-flash"
MEMORY_MODEL_THINKING_DEFAULT = False


def validate_memory_model_base(value):
    """校验并规范独立记忆分析模型的接口 base 地址；空串表示复用聊天接口。

    和记忆向量地址同一套约束：拒绝用户名 / 密码、query、fragment、没有主机或非
    http(s) 的地址，避免把秘密写进状态或让请求打到意外主机。调用方处理 ValueError。
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    if any(char.isspace() for char in raw):
        raise ValueError("记忆模型接口地址不能包含空白字符")
    if "?" in raw or "#" in raw:
        raise ValueError("记忆模型接口地址不能带 query 或 fragment")
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("记忆模型接口地址格式不正确") from exc
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("记忆模型接口地址要以 http:// 或 https:// 开头，并带主机名")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("记忆模型接口地址不能包含用户名或密码")
    base = raw.rstrip("/")
    if base.casefold().endswith("/chat/completions"):
        base = base[: -len("/chat/completions")].rstrip("/")
    return base


def _clean_memory_model_base(value):
    """读取历史 / 聊天配置时的安全规范化：非法地址一律当空，不把秘密带进状态。"""
    try:
        return validate_memory_model_base(value)
    except ValueError:
        return ""


def _memory_model_chat_base(data):
    """同一份配置快照里聊天接口当前生效的 base（复用模式用），已做安全规范化。"""
    raw = str(data.get("chat_base") or "").strip() or str(BASE_URL or "").strip()
    return _clean_memory_model_base(raw)


def _memory_model_chat_key(data):
    """同一份配置快照里聊天 Key 当前生效的值（复用模式用）。"""
    return str(data.get("chat_key") or "").strip() or str(API_KEY or "").strip()


def memory_model_state():
    """一次读盘得到独立记忆分析模型当前生效的完整配置（含 Key，只给内部调用方用）。

    模型、接口地址、Key 来源、思考开关都来自同一次 _load() 快照，避免并发更新拼出
    「新地址 + 旧 Key」。Key 归属：
      · 独立 Key 只在其 memory_llm_key_base 等于当前生效地址时使用；
      · 自定义接口地址（memory_llm_base 非空）绝不回退聊天 Key；
      · 复用聊天接口（memory_llm_base 为空）且没有可用独立 Key 时使用聊天 Key；
      · 聊天地址变了以后，旧独立 Key 因绑定地址不匹配自动停用（不会跟过去）。
    """
    data = _load()
    model_override = str(data.get("memory_llm_model") or "").strip()
    model = model_override or MEMORY_MODEL_DEFAULT
    chat_base = _memory_model_chat_base(data)
    base_override = _clean_memory_model_base(str(data.get("memory_llm_base") or "").strip())
    custom_base = bool(base_override)
    effective_base = base_override or chat_base

    admin_key = str(data.get("memory_llm_key") or "")
    key_bound = _clean_memory_model_base(str(data.get("memory_llm_key_base") or ""))
    key = ""
    key_source = "none"
    if admin_key and effective_base and key_bound and key_bound == effective_base:
        key, key_source = admin_key, "dedicated"
    elif not custom_base:
        chat_key_value = _memory_model_chat_key(data)
        if chat_key_value:
            key, key_source = chat_key_value, "chat"
    key_stale = bool(admin_key) and bool(effective_base) and key_bound != effective_base

    thinking_raw = data.get("memory_llm_thinking")
    thinking = thinking_raw if isinstance(thinking_raw, bool) else MEMORY_MODEL_THINKING_DEFAULT
    # 自定义地址允许不带 Key（自建 / 内网无鉴权服务）；复用聊天接口时必须拿得到聊天 Key。
    configured = bool(model and effective_base and (key or custom_base))

    return {
        "model": model,
        "model_override": model_override,
        "default_model": MEMORY_MODEL_DEFAULT,
        "base_url": effective_base,
        "base_override": base_override,
        "base_mode": "custom" if custom_base else "reuse",
        "custom_base": custom_base,
        "chat_base_url": chat_base,
        "key": key,
        "key_source": key_source,
        "key_stale": key_stale,
        "thinking": thinking,
        "thinking_override": thinking_raw if isinstance(thinking_raw, bool) else None,
        "thinking_default": MEMORY_MODEL_THINKING_DEFAULT,
        "configured": configured,
    }


def memory_model_configured():
    """独立记忆分析模型当前配置是否足以发起调用（不含网络连通性探测）。"""
    return memory_model_state()["configured"]


def reset_memory_model():
    """恢复独立记忆模型全部默认：默认模型、复用聊天接口与聊天 Key、关闭思考。"""
    with _lock:
        data = dict(_load())
        data["memory_llm_model"] = ""
        data["memory_llm_base"] = ""
        data["memory_llm_key"] = ""
        data["memory_llm_key_base"] = ""
        data["memory_llm_thinking"] = None
        _write(data)
    return memory_model_state()


def update_memory_model(
    model=None,
    base_url=None,
    key="",
    thinking=None,
    clear_key=False,
    reset=False,
):
    """改独立记忆模型配置。None = 这项不改。

    model:
      None = 不改；"" = 恢复默认模型；非空 = 单独指定模型。
    base_url:
      None = 不改；"" = 复用聊天接口；非空 = 自定义接口地址（校验并去掉 /chat/completions）。
    key:
      非空 = 设独立 Key，绑定到本次更新后的生效地址；
      空 = 不改 Key（但换地址时旧 Key 会作废）。
    thinking:
      None = 不改；True / False = 显式设置（默认关闭）。
    clear_key:
      True = 清掉独立 Key。复用聊天接口时回到聊天 Key；自定义地址时变为不带 Key
      （不回退聊天 Key）。和 key 同时给会报错。
    reset:
      True = 恢复全部默认（等价于 reset_memory_model），不能和其他修改项一起提交。
    """
    key = (key or "").strip()
    if clear_key and key:
        raise ValueError("清除独立 Key 和填写新 Key 不能同时进行")
    if reset:
        if (
            model is not None
            or base_url is not None
            or key
            or thinking is not None
            or clear_key
        ):
            raise ValueError("恢复默认不能和修改项一起提交")
        return reset_memory_model()

    base_provided = base_url is not None
    new_base_raw = validate_memory_model_base(base_url) if base_provided else None

    # 先做参数校验，再进锁；避免拿着锁做地址解析。
    with _lock:
        data = dict(_load())
        old_raw_base = _clean_memory_model_base(str(data.get("memory_llm_base") or ""))
        chat_base = _memory_model_chat_base(data)
        changed = False

        if base_provided and new_base_raw != old_raw_base:
            # 接口地址变了：旧独立 Key 只属于旧地址，立即作废（除非这次同时给了新 Key）
            data["memory_llm_base"] = new_base_raw
            changed = True
            if not key:
                data["memory_llm_key"] = ""
                data["memory_llm_key_base"] = ""

        current_raw_base = new_base_raw if base_provided else old_raw_base
        effective_base = current_raw_base or chat_base

        if key:
            data["memory_llm_key"] = key
            data["memory_llm_key_base"] = effective_base
            changed = True
        elif clear_key:
            data["memory_llm_key"] = ""
            data["memory_llm_key_base"] = ""
            changed = True

        if model is not None:
            model_name = (model or "").strip()
            if data.get("memory_llm_model") != model_name:
                data["memory_llm_model"] = model_name
                changed = True

        if thinking is not None:
            thinking_value = bool(thinking)
            if data.get("memory_llm_thinking") is not thinking_value:
                data["memory_llm_thinking"] = thinking_value
                changed = True

        if changed:
            _write(data)
    return memory_model_state()


# ---------- 检查更新 ----------

def update_remote():
    """「检查更新」从哪拉：gitee / github。没配过就是 gitee。"""
    name = _load()["update_remote"]
    return name if name in UPDATE_REMOTES else DEFAULT_UPDATE_REMOTE


def set_update_remote(name):
    """记住了就存下来，下次打开后台还是它。"""
    name = (name or "").strip().lower()
    if name not in UPDATE_REMOTES:
        return
    with _lock:
        data = _load()
        data["update_remote"] = name
        _write(data)


# ---------- 对话上下文 ----------
# 模型能吃多少 token。聊天页那个「上下文 xx%」和自动压缩都按它算（见 deck/context.py）。

def context_limit():
    """当前生效的上下文窗口大小（token）。后台没配过就用 config.py / .env 里的。"""
    try:
        value = int(_load()["context_limit"])
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else CONTEXT_LIMIT


def set_context_limit(value):
    """改上下文窗口大小。存下来立刻生效——每次估算都现问一次。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return
    if value <= 0:
        return
    with _lock:
        data = _load()
        data["context_limit"] = value
        _write(data)


# ---------- 系统提示词（人设）----------
# 后台能整段改。改过的存在 admin.json 里（不进 git），所以更新代码不会把它冲掉。
# 取用的时机是「开会话的时候」（见 core.DeckAgent.__init__）：改完新开的会话就是新的，
# 已经在聊的那个还留着旧的那份——它的历史第一条在开会话时就已经定下来了。

PROMPT_LIMIT = 40000       # 整段提示词的字数上限，挡住误粘贴一整本书进来


def prompt_text():
    """后台改过的系统提示词。没改过就是空串。"""
    return _load()["prompt"].strip()


def system_prompt():
    """实际生效的系统提示词。

    现在提示词归「人设」管（persona.py），每个身份卡一份；这里保留函数名，
    是为了让 core.py / admin.py 那些老调用点不用改。
    """
    from . import persona

    try:
        return persona.build_prompt()
    except Exception:                    # noqa: BLE001
        return prompt_text() or SYSTEM_PROMPT


def set_prompt(text):
    """存后台改的系统提示词。传空串（或只有空白）= 清掉改动，回到内置那份。

    太长直接拒——admin.json 每次读写都是整份，塞个几兆进去会把后台卡死。
    """
    text = (text or "").strip()
    if len(text) > PROMPT_LIMIT:
        raise ValueError(f"提示词太长了，最多 {PROMPT_LIMIT} 个字（现在 {len(text)} 个）")
    with _lock:
        data = _load()
        data["prompt"] = text
        _write(data)
    return text
