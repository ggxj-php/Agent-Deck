"""「我的视频」接口：列表 / 详情 / 代理下载 / 取消 / 删除。

渲染服务（另一台机器）只有一个全局队列，`GET /api/videos` 返回的是所有人的任务，
所以这里**不用它的列表接口**，只认本地 `video_jobs` 表——表里记了 user_id，
所有读写都先按当前用户过滤，别人的任务 id 拿到手也是 404。

令牌只留在服务端：网页和 App 都不碰渲染服务的地址和 token，下载走
`/api/videos/{id}/file` 代理（同样校验归属）。
"""
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import video as video_mod
from .admin import _require

router = APIRouter()

CHUNK = 64 * 1024
# 文件名里不能出现的字符（Windows 和 Android 都按这个来）
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _user(request):
    """当前登录用户；中间件已经保证进到这里的人一定登录了。"""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="还没登录")
    return user


def _mine(job_id, request):
    """取一条属于当前用户的任务，不是本人的当不存在。"""
    user = _user(request)
    row = video_mod.get(job_id, user["id"])
    if not row:
        raise HTTPException(status_code=404, detail="没有这个视频任务")
    return user, row


def _filename(row):
    name = (row.get("title") or row.get("topic") or "视频").strip()
    name = _BAD_NAME.sub("", name)[:60].strip() or "视频"
    return f"{name}.mp4"


def _chunks(resp):
    """把远端响应流一块块吐给前端，结束后一定关掉连接。"""
    try:
        for chunk in resp.iter_content(CHUNK):
            if chunk:
                yield chunk
    finally:
        resp.close()


@router.get("/api/videos")
def list_videos(request: Request):
    """我的任务列表（先问一遍远端最新状态，问过 8 秒内的不重复问）。"""
    user = _user(request)
    if not video_mod.configured():
        return {"ok": True, "configured": False, "items": [], "summary": video_mod.summary(user["id"])}
    video_mod.refresh(user["id"])
    rows = video_mod.list_for_user(user["id"])
    return {
        "ok": True,
        "configured": True,
        "items": [video_mod.public(row) for row in rows],
        "summary": video_mod.summary(user["id"]),
    }


@router.get("/api/videos/{job_id}")
def get_video(job_id: str, request: Request):
    """单条任务：还在跑就顺手刷一次最新状态。"""
    user, row = _mine(job_id, request)
    if video_mod.configured() and row.get("state") in video_mod.ACTIVE_STATES:
        video_mod.refresh(user["id"], job_id=job_id, force=True)
        row = video_mod.get(job_id, user["id"]) or row
    return {"ok": True, "video": video_mod.public(row)}


@router.get("/api/videos/{job_id}/file")
def video_file(job_id: str, request: Request, inline: int = 0):
    """成片代理下载。inline=1 给页面上的 <video> 直接播，否则按附件下载。"""
    _, row = _mine(job_id, request)
    if row.get("state") != "done":
        raise HTTPException(status_code=409, detail="这条视频还没生成好")

    resp, err = video_mod.open_stream(job_id)
    if resp is None:
        raise HTTPException(status_code=502, detail=err or "取不到成片")

    name = _filename(row)
    disposition = "inline" if inline else "attachment"
    headers = {
        # 中文文件名按 RFC 5987 走 filename*，ASCII 兜底名给老浏览器
        "Content-Disposition": f"{disposition}; filename=\"video.mp4\"; "
                               f"filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=0, no-store",
        "Referrer-Policy": "no-referrer",
    }
    length = resp.headers.get("Content-Length")
    if length and not inline:
        headers["Content-Length"] = length
    return StreamingResponse(_chunks(resp), media_type="video/mp4", headers=headers)


@router.post("/api/videos/{job_id}/cancel")
def cancel_video(job_id: str, request: Request):
    """取消排队中的任务（已经在渲染的取消不了，会如实返回原因）。"""
    user, row = _mine(job_id, request)
    if row.get("state") != "queued":
        raise HTTPException(status_code=400, detail="已经在渲染了，取消不了")
    result = video_mod.cancel(job_id)
    # 不管成没成都刷一次：远端可能已经开跑，本地还停在「排队中」的话，
    # 用户点取消会一直看到同一条错误
    video_mod.refresh(user["id"], job_id=job_id, force=True)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "取消失败")
    row = video_mod.get(job_id, user["id"]) or row
    return {"ok": True, "video": video_mod.public(row)}


@router.delete("/api/videos/{job_id}")
def delete_video(job_id: str, request: Request):
    """从我的列表里删掉。排队中的会顺手取消，已经在渲染的不动（远端照旧出片）。"""
    user, row = _mine(job_id, request)
    if row.get("state") == "queued":
        video_mod.cancel(job_id)
    video_mod.remove(job_id, user["id"])
    return {"ok": True}



@router.get("/api/admin/videos/{job_id}/file")
def admin_video_file(job_id: str, request: Request, inline: int = 0):
    """管理员看 / 下载任意用户的成片（跳过归属校验，但仍要管理员身份）。"""
    _require(request)
    row = video_mod.get_any(job_id)
    if not row:
        raise HTTPException(status_code=404, detail="没有这个视频任务")
    if row.get("state") != "done":
        raise HTTPException(status_code=409, detail="这条视频还没生成好")
    resp, err = video_mod.open_stream(job_id)
    if resp is None:
        raise HTTPException(status_code=502, detail=err or "取不到成片")
    name = _filename(row)
    disposition = "inline" if inline else "attachment"
    headers = {
        "Content-Disposition": f"{disposition}; filename=\"video.mp4\"; "
                               f"filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=0, no-store",
        "Referrer-Policy": "no-referrer",
    }
    length = resp.headers.get("Content-Length")
    if length and not inline:
        headers["Content-Length"] = length
    return StreamingResponse(_chunks(resp), media_type="video/mp4", headers=headers)
