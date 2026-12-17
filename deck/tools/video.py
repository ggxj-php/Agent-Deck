"""视频生成工具：把用户想看的科普短片交给渲染服务排队，任务归当前用户。

**这里只负责「下单」，不负责「取货」**：渲染服务是串行排队的（单条耗时看片长，接口会给动态预估），
提交完只会拿到任务 id 和排队位置。成片要让用户自己去「我的视频」（网页 `/videos`、
App 抽屉里那个入口）看进度和下载——所以工具回执里明确写了「别在这等、别轮询」，
模型不该为了等视频把一轮对话拖上十几分钟。

每个任务都记了 user_id（见 deck/video.py），查询/下载都按人过滤，互相看不到。
"""
import json
import re

from .. import video

# 渲染服务单条建议 20~60 秒；接口本身没有上限，越长渲染越慢、排队越久。
DURATION_MIN = 15
# 超过这个长度就在回执里提醒「会明显变慢」——只是提醒，不夹取
DURATION_SLOW = 90
TOPIC_MAX = 200

# 问音色时给用户看的选项（顺序跟 audio 服务文档一致，第一个是默认）
VOICE_OPTIONS = (
    "男声 · 纪录片（默认）",
    "男声 · 年轻轻松",
    "男声 · 新闻播报",
    "女声 · 温柔",
    "女声 · 活泼",
)

# 用户/模型可能给 id、中文名或只是一句「温柔点的女声」，这里都收敛成 id
_VOICE_HINTS = (
    ("zh-CN-YunjianNeural", ("yunjian", "云健", "纪录片", "沉稳", "厚重")),
    ("zh-CN-YunxiNeural", ("yunxi", "云希", "年轻", "轻松", "轻快")),
    ("zh-CN-YunyangNeural", ("yunyang", "云扬", "新闻", "播报", "播音")),
    ("zh-CN-XiaoxiaoNeural", ("xiaoxiao", "晓晓", "温柔", "柔和", "亲切")),
    ("zh-CN-XiaoyiNeural", ("xiaoyi", "晓伊", "活泼", "活力", "俏皮")),
)


def _voice_id(raw):
    """把音色说法收敛成接口要的 id。返回 (id, 错误)；空 id 表示用服务端默认。"""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    low = text.lower().replace(" ", "").replace("·", "")
    for vid in video.VOICE_IDS:
        if low == vid.lower():
            return vid, ""
    for vid, keys in _VOICE_HINTS:
        if any(key in low for key in keys):
            return vid, ""
    if "女" in text:
        return "zh-CN-XiaoxiaoNeural", ""
    if "男" in text:
        return video.DEFAULT_VOICE, ""
    listing = "、".join(f"{name}（{vid}）" for vid, name, _ in video.VOICES)
    return "", (f"认不出这个音色「{text}」。可选的只有：{listing}。"
                f"先 ask_user 让用户选，再按上面括号里的 id 传 voice。")


def _rate_text(raw):
    """语速：接受 +10% / -10% / 10，夹在 ±40% 以内；认不出就当没填。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = re.fullmatch(r"([+-]?)(\d{1,2})\s*%?", text)
    if not match:
        return ""
    sign = "-" if match.group(1) == "-" else "+"
    percent = min(40, int(match.group(2)))
    return f"{sign}{percent}%"


def _reply(payload):
    return json.dumps(payload, ensure_ascii=False)


# 这些主题适合用真实执行过程的演示动画（服务端支持把排序过程做成柱状图逐帧动画）
_DEMO_TOPIC_HINTS = ("排序", "冒泡", "选择排序", "插入排序", "快速排序", "归并排序",
                     "堆排序", "希尔排序", "二分查找", "二叉树", "链表")
_DEMO_MARKERS = ("演示", "动画")


def _with_demo_hint(topic, extra):
    """主题适合演示动画、但 extra 没提「演示/动画」时补一句，确保接口做动态演示。"""
    topic = str(topic or "")
    extra = str(extra or "")
    if not any(key in topic for key in _DEMO_TOPIC_HINTS):
        return extra
    if any(key in extra for key in _DEMO_MARKERS):
        return extra
    tip = ("要有排序过程的演示动画（柱状图逐帧展示比较与交换）"
           if "排序" in topic else "要有过程中的演示动画（逐帧展示步骤和状态变化）")
    return (extra + "；" + tip) if extra else tip


def generate_video(topic: str, duration: int = 0, extra: str = "",
                   tts: bool = True, bgm_url: str = "", bgm: str = "",
                   voice: str = "", rate: str = "", images=None,
                   design_mode: str = "") -> str:
    """提交一条视频任务，返回任务 id + 排队位置 + 预计出片时间。"""
    topic = str(topic or "").strip()
    if not topic:
        return _reply({"ok": False, "error": "得给一个视频主题（topic），比如「为什么锂电池会起火」"})
    if len(topic) > TOPIC_MAX:
        topic = topic[:TOPIC_MAX]

    try:
        seconds = int(duration or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return _reply({
            "ok": False,
            "need_duration": True,
            "error": ("还没确认视频要多长。先用 ask_user 问用户要多长的视频"
                      "（给几个选项，比如 30 秒 / 45 秒 / 60 秒 / 90 秒 / 更长让他自己说），"
                      "用户回答后再把秒数传进 duration 重新提交。用户没说就绝不要自己猜默认值；"
                      "只有用户明确说「你定 / 随便 / 按默认」才可以直接定一个。"),
            "options": ["30 秒", "45 秒", "60 秒", "90 秒", "更长（用户自己说）"],
        })
    clamped = False
    if seconds < DURATION_MIN:
        seconds, clamped = DURATION_MIN, True

    if not video.configured():
        return _reply({
            "ok": False,
            "error": "视频生成还没接上（服务端没配渲染服务的地址和令牌），"
                     "跟用户说一声「视频这块现在还不能用」，别硬编一个结果给他。",
        })

    voice_id, rate_text = "", ""
    if tts:
        voice_id, voice_error = _voice_id(voice)
        if voice_error:
            return _reply({
                "ok": False,
                "error": voice_error,
                "options": list(VOICE_OPTIONS),
                "hint": "别自己替用户定音色：用 ask_user 把这几个选项弹给他，选完再重新提交。",
            })
        rate_text = _rate_text(rate)

    owner = video.current_owner()
    result = video.submit(
        topic=topic,
        duration=seconds,
        tts=bool(tts),
        extra=_with_demo_hint(topic, str(extra or "").strip()),
        bgm=str(bgm or "").strip(),
        bgm_url=str(bgm_url or "").strip(),
        voice=voice_id,
        rate=rate_text,
        images=images,
        design_mode=str(design_mode or "").strip(),
    )
    if not result.get("ok"):
        return _reply({
            "ok": False,
            "error": result.get("error") or "提交失败",
            "hint": "把失败原因如实告诉用户，别假装已经排上了。",
        })

    row = video.record(result, owner, topic=topic, voice=voice_id)
    position = result.get("position")
    # 预估时间直接用渲染服务返回的动态值（eta_seconds / note），别再自己拼死分钟数
    eta = str(result.get("note") or "").strip() or (video.eta_text(row, "queued") if row else "")
    payload = {
        "ok": True,
        "job_id": result.get("id"),
        "state": result.get("state") or "queued",
        "position": position,
        "eta": eta,
        "eta_seconds": result.get("eta_seconds"),
        "duration": seconds,
        "tts": bool(tts),
        "voice": voice_id,
        "voice_text": video.voice_name(voice_id) if voice_id else "服务端默认（男声 · 纪录片）",
        "rate": rate_text,
        "bgm": str(bgm or "").strip(),
        "page": "/videos",
        "note": (
            "任务已经提交排队了，**视频不会在这里直接发出来**。用你自己的话告诉用户："
            f"{'排在第 ' + str(position) + ' 位，' if position else '已经进队列，'}"
            f"{eta or '已经进队列'}，"
            "顺便说一句用的是哪个音色，"
            "然后让他去「我的视频」看进度和下载（网页在左边栏最下面，App 在左上角抽屉里）。"
            "**不要在这里等、也不要反复查询进度**，用户可以自己看。"
        ),
    }
    if clamped:
        payload["duration_note"] = (
            f"你要的时长太短，已经按 {seconds} 秒提交（单条最短 {DURATION_MIN} 秒）"
        )
    elif seconds > DURATION_SLOW:
        payload["duration_note"] = (
            f"这条 {seconds} 秒，比常规（20~60 秒）长不少：渲染会明显变慢、排队也更久。"
            "如实告诉用户，别承诺具体的出片时间。"
        )
    if row and row.get("title"):
        payload["title"] = row["title"]
    if images:
        payload["images_count"] = len([u for u in images if str(u or "").strip()])
    return _reply(payload)


def video_task_status(job_id: str = "") -> str:
    """查一条（或最近几条）自己的视频任务现在到哪一步了。"""
    owner = video.current_owner()
    if not video.configured():
        return _reply({"ok": False, "error": "视频生成还没接上（没配渲染服务的地址和令牌）"})

    job_id = str(job_id or "").strip()
    if job_id:
        row = video.get(job_id, owner)
        if not row:
            return _reply({"ok": False,
                           "error": "你名下没有这个任务 id（可能是别人的任务，或者 id 记错了）"})
        video.refresh(owner, job_id=job_id, force=True)
        row = video.get(job_id, owner) or row
        return _reply({"ok": True, "video": video.public(row),
                       "page": "/videos",
                       "note": "把当前进度如实告诉用户：有 frames_text 就说已渲染 x/y 帧，eta 照抄即可；"
                       "还没好就让他自己去「我的视频」看，别在这等。"})

    video.refresh(owner)
    rows = video.list_for_user(owner, limit=5)
    if not rows:
        return _reply({"ok": True, "videos": [],
                       "note": "这个用户还没生成过视频，直接说没有就行。"})
    return _reply({"ok": True, "videos": [video.public(row) for row in rows],
                   "page": "/videos"})


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "generate_video",
            "description": (
                "生成一条科普短视频（1280×720，建议 20~60 秒；可以更长，没有硬上限，只是渲染和排队会明显更久）。"
                "AI 写脚本 + 可选配音 + 可选背景音乐 + 渲染画面。"
                "用户说「做个视频 / 短视频 / 讲解视频 / 动画科普」时用。\n"
                "**动手前必须先问时长（除非用户已经说了）**：用户没说要多长，就先 `ask_user` 问，"
                "给几个选项（30 秒 / 45 秒 / 60 秒 / 90 秒 / 更长让他自己说），拿到答案再传 duration；"
                "不要不声不响按 45 秒提交，也不要自己猜一个默认值。只有用户已经明确说了时长，"
                "或明确说「你定 / 随便 / 按默认」才可以不问。\n"
                "**然后，把「声音怎么配」问清楚（ask_user），别自己拍板**：\n"
                "1) 先问「要不要配音 + 背景音乐」，选项固定这三个：\n"
                "   「配音 + 背景音乐」→ tts=true、bgm=default；\n"
                "   「只要配音，不要音乐」→ tts=true、bgm=none（或干脆不传 bgm）；\n"
                "   「只要背景音乐，不要人声」→ tts=false（音乐自动当主音轨）。\n"
                "   用户已经明说了（「配个音乐」「纯字幕」）就直接映射，跳过这步。\n"
                "2) 要配音（tts=true）但用户没说音色，再用 ask_user 问一次，options 照抄这五个："
                "「男声 · 纪录片（默认）」「男声 · 年轻轻松」「男声 · 新闻播报」「女声 · 温柔」「女声 · 活泼」，"
                "选完把对应 voice 传进来；用户自己说了（「用女声」「温柔点」）就直接映射，别再问。\n"
                "**提交即返回，不会当场出片**：单条要排队渲染（时长看片长和画面模式，接口会返回动态预估，**别自己写死分钟数**），你只会拿到任务 id、排队位置和预估时间，"
                "所以提交完就把「排第几、大概多久、用的什么声音」告诉用户，让他去「我的视频」页面看进度和下载，"
                "**不要在这等、不要反复查**。\n"
                "其它关键细节（主题、时长、风格）用户没说清也先 ask_user 问一遍。\n"
                "**主题适合用演示动画辅助理解时，必须在 extra 里显式写清楚要动画演示，别指望接口自己猜**："
                "比如排序（冒泡/选择/插入的执行过程，柱状图逐帧展示比较、交换、状态变化）、数据结构操作、"
                "算法步骤、数学/物理过程等。extra 里直接写「要有 XX 过程的演示动画（逐帧展示比较/交换/状态变化）」，"
                "只写「讲清楚排序」不够——接口可能只做静态讲解。排序类服务端能直接用代码演示真实排序过程。\n"
                "要指定背景音乐曲目：bgm 填 default（强制用内置默认曲）或 tech1/tech2/tech3（指定曲目）；"
                "想用用户自传的音频，就让他上传后用 make_public_link 做直链，把 url 填进 bgm（或 bgm_url）。\n"
                "要插图：用户想用自己传的图时，先让他在对话里上传图片，再用 make_public_link 把每张图"
                "做成公网直链，把 url 列表填进 images；用户没传图就别填，渲染服务会自动配图。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "视频主题，一句话说清楚要讲什么，比如「为什么锂电池会起火」",
                    },
                    "duration": {
                        "type": "integer",
                        "description": "目标时长（秒）。**必填，而且必须先问过用户**：用户没说时长就先用 ask_user 问清楚再传，不要自己默认 45；用户说了就按他说的传。没有硬上限，越长渲染越慢。",
                    },
                    "extra": {
                        "type": "string",
                        "description": "额外创作要求，比如「讲得通俗点」「带一个公式」「面向初中生」。**主题适合演示动画时，这里必须显式写「要有 XX 过程的演示动画」**（排序/算法步骤/数据结构/数学物理过程等），别省略。",
                    },
                    "tts": {
                        "type": "boolean",
                        "description": "要不要配音，默认 true；false 就是无声视频（字幕还在画面上，"
                                       "背景音乐会自动当主音轨）。用户没说要不要配音/配乐时，先 ask_user 问清楚再定。",
                    },
                    "voice": {
                        "type": "string",
                        "description": (
                            "配音音色 id（tts=true 时用）。可选："
                            "zh-CN-YunjianNeural = 男声 · 纪录片（默认，沉稳厚重）；"
                            "zh-CN-YunxiNeural = 男声 · 年轻轻松；"
                            "zh-CN-YunyangNeural = 男声 · 新闻播报；"
                            "zh-CN-XiaoxiaoNeural = 女声 · 温柔；"
                            "zh-CN-XiaoyiNeural = 女声 · 活泼。"
                            "用户没说过就先用 ask_user 问，别自己选。"
                        ),
                    },
                    "rate": {
                        "type": "string",
                        "description": "语速，可填 +10% / -10%（范围 ±40%，默认不调）。用户没提就别填。",
                    },
                    "bgm": {
                        "type": "string",
                        "description": (
                            "背景音乐策略。可选：none（不加）、default（强制用内置默认曲，配音+音乐）、"
                            "tech1/tech2/tech3（指定曲目）、或 http/https 直链（用户自传音频，先用 make_public_link 做直链）。"
                            "不传 = 有配音就不加音乐、无配音自动配默认曲。"
                            "用户要不要音乐，先 ask_user 问清楚（配音+音乐 / 只要配音 / 只要音乐），别自己定。"
                        ),
                    },
                    "bgm_url": {
                        "type": "string",
                        "description": "背景音乐直链（http/https，mp3/wav/m4a 等）。用户自传音频时："
                                       "先让他在对话里上传，再用 make_public_link 做直链，把 url 填这里。"
                                       "已经用 bgm 传了直链就别再填这个。",
                    },
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "用户自己提供的插图，公网直链数组（http/https，jpg/png 等，"
                                       "最多 20 张）。用户想用自己传的图时：先让他在对话里上传图片，"
                                       "再用 make_public_link 把每张图做成直链，把返回的 url 列表填到这里。"
                                       "用户没传图就别填——不填时渲染服务会自动配图（openverse），"
                                       "不要为了凑数去网上随便抓图。",
                    },
                    "design_mode": {
                        "type": "string",
                        "description": "画面生成方式：ai（默认，每条单独写一套画面）/ template（用内置模板，更快更稳）。"
                                       "用户没特别要求就别填。",
                    },
                },
                "required": ["topic", "duration"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "video_task_status",
            "description": (
                "查用户自己的视频任务进度。**只在用户主动问起**（「我那个视频好了吗」）时调一次；"
                "提交完不要用它在后台轮询。不传 job_id 就返回最近几条任务。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "任务 id，留空 = 看最近几条"},
                },
                "required": [],
            },
        },
    },
]
