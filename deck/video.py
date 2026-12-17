"""AI 短视频生成：对接另一台服务器上的渲染服务，任务按用户隔离。

那个服务提交即返回、后台串行排队渲染（单条耗时看片长与画面模式，接口会返回动态预估），所以这里不做任何「等结果」
的事——提交完把排队位置记下来就结束，成片由用户自己去「我的视频」页面看和下载。

**隔离怎么做的**：渲染服务自己只有一个全局队列，`GET /api/videos` 返回的是所有人
的任务。所以本地建一张 `video_jobs` 表，谁提交的就记谁的 user_id；查询、下载、取消
一律先按 user_id 过滤，别人的任务 id 拿到手也打不开（跟临时下载链接一个路子）。

token 只在服务端用，绝不发给前端：网页/App 下载走 `/api/videos/{id}/file` 代理。
"""
import threading
import time

import requests

from . import db, settings
from .config import VIDEO_BASE_URL, VIDEO_TOKEN

CONNECT_TIMEOUT = 8
READ_TIMEOUT = 25
# 下载成片：连上之后允许长时间安静（几 MB 的 mp4，慢点也别掐）
DOWNLOAD_TIMEOUT = (10, 300)

# 预估时间以渲染服务返回的 eta_seconds / note 为准（动态计算），本地不再写死分钟数；
# 只有远端没给 eta_seconds 时，estimate_text 才兜底说一句「排队中」。
# 页面上任务列表最多显示多少条
LIST_LIMIT = 40
# 刷新远端状态时，同一批最多问几个（防止一次请求打一串）
REFRESH_BATCH = 6
# 刚问过的任务隔这么久再问，页面每 10 秒轮询也不会把对方接口打爆
REFRESH_COOLDOWN = 8.0

STAGES = {
    "queued": "排队中",
    "script": "写脚本 / 分镜",
    "tts": "合成配音",
    "render": "渲染画面",
    "bgm": "处理背景音乐",
    "mux": "混流导出",
    "done": "已完成",
    "failed": "失败了",
    "cancelled": "已取消",
}

ACTIVE_STATES = ("queued", "running")

# 渲染服务那边的配音已经换成 edge-tts，可选音色就这几个（不传 = 服务端默认）。
# (id, 中文名, 听感) —— 名字给用户看，id 传给接口，别搞混。
VOICES = (
    ("zh-CN-YunjianNeural", "男声 · 纪录片", "沉稳厚重，适合严肃科普、事故解析"),
    ("zh-CN-YunxiNeural", "男声 · 年轻轻松", "偏年轻、语调轻快，适合轻松话题"),
    ("zh-CN-YunyangNeural", "男声 · 新闻播报", "标准播音腔，字正腔圆"),
    ("zh-CN-XiaoxiaoNeural", "女声 · 温柔", "柔和亲切，适合日常科普"),
    ("zh-CN-XiaoyiNeural", "女声 · 活泼", "轻快有活力，适合趣味内容"),
)
VOICE_IDS = tuple(item[0] for item in VOICES)
DEFAULT_VOICE = VOICE_IDS[0]


def voice_name(voice_id):
    """音色 id → 中文名；不认识的返回原值。"""
    voice_id = str(voice_id or "")
    for vid, name, _ in VOICES:
        if vid == voice_id:
            return name
    return voice_id

_OWNER = threading.local()


def set_owner(user_id):
    """core 每轮提问前设置，保证提交的任务记在当前用户名下。"""
    _OWNER.value = user_id


def current_owner():
    return getattr(_OWNER, "value", None)


# ---------------- 配置 ----------------

def base_url():
    return (settings.video_base() or VIDEO_BASE_URL or "").strip().rstrip("/")


def token():
    return (settings.video_token() or VIDEO_TOKEN or "").strip()


def configured():
    return bool(base_url() and token())


# ---------------- 调远端接口 ----------------

def _headers():
    return {"Authorization": f"Bearer {token()}", "Accept": "application/json"}


def _error(text, code=0):
    return {"ok": False, "error": text, "code": code}


def submit(topic, duration=45, tts=True, extra="", bgm="", bgm_url="",
           bgm_volume=0.0, voice="", rate="", images=None, design_mode=""):
    """POST /api/videos。返回远端的任务对象；失败返回 {"ok": False, "error": ...}。

    bgm 语义（新文档）：
      - 不传 = 有配音不加音乐，无配音自动用默认曲；
      - "none" / "default" / 曲库 key（tech1/tech2/tech3）/ http 直链。
    用户自传的音频直链仍走 bgm_url（旧字段），这里把它归成 bgm=直链。
    """
    if not configured():
        return _error("还没配置视频服务（后台「接口与 Key → 视频生成」填地址和令牌）")
    body = {"topic": topic, "duration": int(duration or 45), "tts": bool(tts)}
    if extra:
        body["extra"] = extra
    if voice:
        body["voice"] = voice
    if rate:
        body["rate"] = rate
    if design_mode:
        body["design_mode"] = design_mode
    if images is not None:
        # images 三种形态：None（不传，自动配图）、"none"（不配图）、URL 数组。
        if isinstance(images, str):
            body["images"] = images.strip() or "auto"
        elif isinstance(images, (list, tuple)):
            urls = [str(u).strip() for u in images if str(u or "").strip()][:20]
            body["images"] = urls
        else:
            body["images"] = "auto"
    # bgm：优先显式的 bgm（none/default/曲库key），自传直链走 bgm_url 兼容旧字段
    bgm_val = str(bgm or "").strip()
    bgm_url_val = str(bgm_url or "").strip()
    if bgm_val:
        body["bgm"] = bgm_val
    elif bgm_url_val:
        body["bgm"] = bgm_url_val  # http 直链，新文档里 bgm 直接收直链
    if bgm_volume:
        body["bgm_volume"] = float(bgm_volume)
    try:
        resp = requests.post(f"{base_url()}/api/videos", json=body, headers=_headers(),
                             timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    except requests.RequestException as exc:
        return _error(f"连不上视频服务：{exc}")
    try:
        data = resp.json()
    except ValueError:
        return _error(f"视频服务返回了看不懂的内容（HTTP {resp.status_code}）", resp.status_code)
    if resp.status_code not in (200, 201, 202) or not data.get("ok"):
        return _error(str(data.get("error") or f"提交失败（HTTP {resp.status_code}）"),
                      resp.status_code)
    return data


def fetch(job_id):
    """GET /api/videos/{id}。"""
    if not configured():
        return _error("还没配置视频服务")
    try:
        resp = requests.get(f"{base_url()}/api/videos/{job_id}", headers=_headers(),
                            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    except requests.RequestException as exc:
        return _error(f"连不上视频服务：{exc}")
    if resp.status_code == 404:
        return _error("视频服务里没有这个任务了（可能被清理掉了）", 404)
    try:
        data = resp.json()
    except ValueError:
        return _error(f"视频服务返回了看不懂的内容（HTTP {resp.status_code}）", resp.status_code)
    if not data.get("ok"):
        return _error(str(data.get("error") or f"查询失败（HTTP {resp.status_code}）"),
                      resp.status_code)
    return data


def cancel(job_id):
    """DELETE /api/videos/{id}：只有排队中的能取消。"""
    if not configured():
        return _error("还没配置视频服务")
    try:
        resp = requests.delete(f"{base_url()}/api/videos/{job_id}", headers=_headers(),
                               timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    except requests.RequestException as exc:
        return _error(f"连不上视频服务：{exc}")
    try:
        data = resp.json() or {}
    except ValueError:
        data = {}
    if not data.get("ok"):
        msg = str(data.get("error") or "").strip()
        low = msg.lower()
        # 远端只会拒一种情况：已经开始渲染了。原文是英文，转成人话再给前端
        if "only queued" in low or resp.status_code == 400:
            msg = "已经开始渲染了，这条取消不了"
        return _error(msg or "取消失败", resp.status_code)
    return data


def open_stream(job_id):
    """打开成片的响应流（调用方负责 close）。返回 (response, 错误)。"""
    if not configured():
        return None, "还没配置视频服务"
    try:
        resp = requests.get(f"{base_url()}/api/videos/{job_id}/file", headers=_headers(),
                            timeout=DOWNLOAD_TIMEOUT, stream=True)
    except requests.RequestException as exc:
        return None, f"连不上视频服务：{exc}"
    if resp.status_code != 200:
        try:
            detail = (resp.json() or {}).get("error") or f"HTTP {resp.status_code}"
        except ValueError:
            detail = f"HTTP {resp.status_code}"
        resp.close()
        return None, str(detail)
    return resp, ""


# ---------------- 本地任务表（按用户隔离） ----------------

_COLUMNS = ("id, user_id, topic, title, state, stage, progress, position, error, "
            "duration, tts, voice, duration_seconds, eta_seconds, eta_note, "
            "frames_done, frames_total, created_at, updated_at, seen_at")


def _row(item):
    """把一行 sqlite 记录转成 dict。"""
    return {key: item[key] for key in item.keys()}


def record(job, owner, topic="", voice=""):
    """提交成功后落库：这条任务归 owner。

    提交响应里只有 id / state / position，没有主题（`result` 要等成片才有），
    所以主题由调用方传进来，别指望从响应里读。
    """
    now = time.time()
    result = job.get("result") or {}
    title = str(result.get("title") or "").strip()
    with db.cursor() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO video_jobs "
            "(id, user_id, topic, title, state, stage, progress, position, error, "
            " duration, tts, voice, duration_seconds, eta_seconds, eta_note, "
            " frames_done, frames_total, created_at, updated_at, seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(job.get("id") or ""),
                int(owner or 0),
                str(job.get("topic") or result.get("topic") or topic or ""),
                title,
                str(job.get("state") or "queued"),
                str(job.get("stage") or "queued"),
                float(job.get("progress") or 0),
                job.get("position"),
                str(job.get("error") or ""),
                int(job.get("duration") or result.get("duration") or 0),
                1 if job.get("tts", True) else 0,
                str(voice or job.get("voice") or ""),
                float(result.get("duration_seconds") or 0),
                job.get("eta_seconds"),
                str(job.get("note") or ""),
                job.get("frames_done"),
                job.get("frames_total"),
                float(job.get("created_at") or now),
                float(job.get("updated_at") or now),
                now,
            ),
        )
    return get(job.get("id"), owner)


def _apply(conn, job_id, remote):
    """把远端的最新状态写回本地（只更新状态类字段）。"""
    result = remote.get("result") or {}
    sets = [
        "state = ?", "stage = ?", "progress = ?", "position = ?", "error = ?",
        "updated_at = ?", "seen_at = ?",
    ]
    values = [
        str(remote.get("state") or "unknown"),
        str(remote.get("stage") or ""),
        float(remote.get("progress") or 0),
        remote.get("position"),
        str(remote.get("error") or ""),
        float(remote.get("updated_at") or time.time()),
        time.time(),
    ]
    title = str(result.get("title") or "").strip()
    if title:
        sets.append("title = ?")
        values.append(title)
    if result.get("duration_seconds"):
        sets.append("duration_seconds = ?")
        values.append(float(result["duration_seconds"]))
    if "eta_seconds" in remote:
        sets.append("eta_seconds = ?")
        values.append(remote.get("eta_seconds"))
    if "note" in remote:
        sets.append("eta_note = ?")
        values.append(str(remote.get("note") or ""))
    if "frames_done" in remote:
        sets.append("frames_done = ?")
        values.append(remote.get("frames_done"))
    if "frames_total" in remote:
        sets.append("frames_total = ?")
        values.append(remote.get("frames_total"))
    values.append(job_id)
    conn.execute(f"UPDATE video_jobs SET {', '.join(sets)} WHERE id = ?", values)


def get(job_id, owner):
    """读一条任务；不是本人的一律当不存在。"""
    with db.cursor() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM video_jobs WHERE id = ? AND user_id = ?",
            (str(job_id or ""), int(owner or 0)),
        ).fetchone()
    return _row(row) if row else None


def list_for_user(owner, limit=LIST_LIMIT):
    """我的任务，新的在前。"""
    with db.cursor() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM video_jobs WHERE user_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (int(owner or 0), int(limit)),
        ).fetchall()
    return [_row(row) for row in rows]


# ---------------- 后台：全站任务（管理员用） ----------------

_COLS_QUALIFIED = ", ".join("v." + col.strip() for col in _COLUMNS.split(","))


def list_all(limit=200):
    """后台用：所有用户的任务，新的在前，每条带用户名。

    用户被删掉后 user_id 对不上，用户名返回空串，页面显示「已删除用户」。
    """
    with db.cursor() as conn:
        rows = conn.execute(
            f"SELECT {_COLS_QUALIFIED}, u.name AS user_name FROM video_jobs v "
            "LEFT JOIN users u ON u.id = v.user_id "
            "ORDER BY v.created_at DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        ).fetchall()
    return [_row(row) for row in rows]


def get_any(job_id):
    """后台用：不按用户过滤地取一条任务。"""
    with db.cursor() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM video_jobs WHERE id = ?", (str(job_id),)
        ).fetchone()
    return _row(row) if row else None


def summary_all():
    """后台顶部数字：按状态统计全站任务量。"""
    with db.cursor() as conn:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM video_jobs GROUP BY state"
        ).fetchall()
        users = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS n FROM video_jobs"
        ).fetchone()
    counts = {str(row["state"]): int(row["n"]) for row in rows}
    queued = counts.get("queued", 0)
    running = counts.get("running", 0)
    return {
        "total": sum(counts.values()),
        "queued": queued,
        "running": running,
        "active": queued + running,
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "cancelled": counts.get("cancelled", 0),
        "users": int(users["n"]) if users else 0,
    }


def refresh_all(force=True, budget=REFRESH_BATCH):
    """后台用：把所有用户还在跑的任务问一遍最新状态。

    渲染服务是 2 核小机器，正在渲染时别并发，一次最多问 budget 条；
    管理员再点一次刷新会接着问下一批。
    """
    if not configured():
        return []
    with db.cursor() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM video_jobs WHERE state IN (?, ?) "
            "ORDER BY created_at ASC",
            ACTIVE_STATES,
        ).fetchall()
    now = time.time()
    picked = []
    for item in rows:
        row = _row(item)
        if not force and now - float(row["seen_at"] or 0) < REFRESH_COOLDOWN:
            continue
        picked.append(row)
    picked = picked[:int(budget)]
    done = []
    for row in picked:
        remote = fetch(row["id"])
        if remote.get("ok"):
            with db.cursor() as conn:
                _apply(conn, row["id"], remote)
        done.append(row["id"])
    return done


def remove(job_id, owner):
    """从我的列表里删掉一条记录（只删本地记录，远端产物照旧留在渲染服务器上）。"""
    with db.cursor() as conn:
        cur = conn.execute("DELETE FROM video_jobs WHERE id = ? AND user_id = ?",
                           (str(job_id or ""), int(owner or 0)))
        return cur.rowcount > 0


def refresh(owner, job_id=None, force=False):
    """把还在跑的任务状态问一遍最新（只问自己的任务）。

    job_id 给了就只刷这一条；没给就刷「还没结束」的那几条。刚问过（REFRESH_COOLDOWN
    以内）的跳过，所以页面每 10 秒轮询一次也不会把渲染服务的接口打爆。
    远端连不上时保持本地状态不动——不能让页面整个崩成 500。
    """
    if not configured():
        return []
    rows = [get(job_id, owner)] if job_id else list_for_user(owner)
    rows = [row for row in rows if row]
    now = time.time()
    picked = []
    for row in rows:
        if job_id is None and row["state"] not in ACTIVE_STATES:
            continue
        if not force and now - float(row["seen_at"] or 0) < REFRESH_COOLDOWN:
            continue
        picked.append(row)
    picked = picked[:REFRESH_BATCH]
    if not picked:
        return []

    # 顺序问，别并发：对方是 2 核的小机器，正在渲染时并发查询只会添乱
    out = []
    for row in picked:
        remote = fetch(row["id"])
        if remote.get("ok"):
            with db.cursor() as conn:
                _apply(conn, row["id"], remote)
        out.append(row["id"])
    return out


# ---------------- 给前端/工具看的整理 ----------------

def stage_text(stage, state=""):
    if state == "queued":
        return STAGES["queued"]
    if state == "cancelled":
        return STAGES["cancelled"]
    return STAGES.get(stage or "", stage or "")


def _fmt_seconds(seconds):
    """把秒数说成人话：45 秒 / 6 分 17 秒 / 1 小时 2 分。"""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return "不到 1 秒"
    if total < 60:
        return f"{total} 秒"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分钟"
    hours, mins = divmod(minutes, 60)
    return f"{hours} 小时 {mins} 分" if mins else f"{hours} 小时"


def estimate_text(state, position):
    """兜底文案：只有渲染服务没给 eta_seconds 时才用，不再写死分钟数。"""
    if state == "running":
        return "正在生成，等下一次刷新会给出预估时间"
    if state == "queued":
        try:
            pos = max(1, int(position or 1))
        except (TypeError, ValueError):
            pos = 1
        ahead = pos - 1
        if ahead <= 0:
            return "排队中，下一个就轮到它"
        return f"排队中，前面还有 {ahead} 个任务"
    return ""


def eta_text(row, state):
    """预计出片时间：用渲染服务返回的 eta_seconds，按刷新时间做倒计时。

    远端没给（老服务 / 刚提交还没刷到）才退回 estimate_text。
    """
    if state == "done":
        return "已完成"
    if state == "failed":
        return str(row.get("eta_note") or "").strip() or "生成失败，可重新提交"
    if state == "cancelled":
        return str(row.get("eta_note") or "").strip() or "已取消"
    eta = row.get("eta_seconds")
    if eta is None:
        return estimate_text(state, row.get("position"))
    try:
        remaining = float(eta) - max(0.0, time.time() - float(row.get("seen_at") or 0))
    except (TypeError, ValueError):
        return estimate_text(state, row.get("position"))
    if remaining <= 0:
        return "预计快出片了"
    if state == "queued":
        try:
            ahead = max(0, int(row.get("position") or 1) - 1)
        except (TypeError, ValueError):
            ahead = 0
        prefix = f"前面还有 {ahead} 个任务，" if ahead else "排队中，"
        return f"{prefix}预计约 {_fmt_seconds(remaining)}后出片"
    total = row.get("frames_total")
    if total:
        try:
            return (f"正在渲染 {int(row.get('frames_done') or 0)}/{int(total)} 帧，"
                    f"预计还需约 {_fmt_seconds(remaining)}")
        except (TypeError, ValueError):
            pass
    return f"正在生成，预计还需约 {_fmt_seconds(remaining)}"


def _render_percent(row):
    """渲染阶段按已渲染帧数算百分比（比远端 progress 更细）；没有帧数返回 None。"""
    total = row.get("frames_total")
    done = row.get("frames_done")
    if not total or done is None:
        return None
    try:
        pct = int(round(float(done) / float(total) * 100))
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return max(0, min(100, pct))


def public(row):
    """一行记录 → 网页/App 用的结构（不带 token，不带别人信息）。"""
    state = str(row.get("state") or "unknown")
    progress = float(row.get("progress") or 0)
    item = {
        "id": row.get("id"),
        "topic": row.get("topic") or "",
        "title": row.get("title") or row.get("topic") or "",
        "state": state,
        "stage": row.get("stage") or "",
        "stage_text": stage_text(row.get("stage"), state),
        "progress": round(progress, 4),
        "percent": int(round(progress * 100)),
        "position": row.get("position"),
        "error": row.get("error") or "",
        "duration": row.get("duration") or 0,
        "duration_seconds": round(float(row.get("duration_seconds") or 0), 1),
        "tts": bool(row.get("tts")),
        "voice": row.get("voice") or "",
        "voice_text": voice_name(row.get("voice")) if row.get("voice") else "",
        "created_at": float(row.get("created_at") or 0),
        "updated_at": float(row.get("updated_at") or 0),
        "eta": eta_text(row, state),
        "eta_seconds": row.get("eta_seconds"),
        "frames_done": row.get("frames_done"),
        "frames_total": row.get("frames_total"),
        "frames_text": (f"{int(row['frames_done'] or 0)}/{int(row['frames_total'])} 帧"
                        if row.get("frames_total") else ""),
        "render_percent": _render_percent(row),
        "can_cancel": state == "queued",
        "can_download": state == "done",
        "download_url": f"/api/videos/{row.get('id')}/file" if state == "done" else "",
    }
    return item


def summary(owner):
    """给页面顶部那几个数：排队/进行中/已完成。"""
    rows = list_for_user(owner)
    return {
        "total": len(rows),
        "active": sum(1 for r in rows if r.get("state") in ACTIVE_STATES),
        "done": sum(1 for r in rows if r.get("state") == "done"),
    }
