"""长期记忆的 REST 管理：/api/memory。

只服务登录用户本人，账号身份**只从 request.state.user 取**（app.py 的 require_login
已经解析好），请求体 / 查询参数里的 owner 一概不认。所有写操作都要求自定义头
`X-Memory-Action: 1`：跨站表单 / 简单请求带不了这个头，等于给 Cookie 鉴权再加一层
CSRF 闸；同时响应一律 no-store，记忆内容别留在浏览器 / 代理缓存里。

管理接口只回 snapshot（{enabled, revision, items:[{id, text}]}），不暴露向量和来源。
别人的条目与「不存在」一律 404，不泄露 ID 归属。写操作全部返回最新 snapshot。
"""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import memory

router = APIRouter()

# 记忆内容是用户隐私：任何响应都不许被缓存。
_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
}

_ACTION_HEADER = "x-memory-action"


class MemoryToggle(BaseModel):
    enabled: bool


class MemoryEdit(BaseModel):
    text: str


def _owner(request):
    """只信服务端登录身份；ID 不是正整数就当没登录（正常账号都是正整数）。"""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="还没登录")
    owner = user.get("id") if isinstance(user, dict) else None
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise HTTPException(status_code=401, detail="登录身份无效")
    return owner


def _require_action(request):
    """写请求必须带自定义头，挡掉跨站简单请求。"""
    if (request.headers.get(_ACTION_HEADER) or "").strip() != "1":
        raise HTTPException(
            status_code=400, detail="写请求缺少 X-Memory-Action: 1"
        )


def _snapshot_response(data):
    """写操作都返回最新 snapshot（dict）；统一挂 no-store。"""
    return JSONResponse(content=data, headers=_NO_STORE)


def _error(exc, default_status=400):
    """把存储层的 ValueError / KeyError 映射成 HTTP 状态。

    关闭状态下编辑是 409（不是参数错）；文本不合法是 400；条目不存在 / 属于别人
    是 404。
    """
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="没有这条记忆")
    message = str(exc)
    status = 409 if "关闭" in message else default_status
    return HTTPException(status_code=status, detail=message)


@router.get("/api/memory")
def get_memory(request: Request):
    """当前账号的记忆快照（默认关、空列表）。"""
    return _snapshot_response(memory.snapshot(_owner(request)))


@router.put("/api/memory")
def put_memory(req: MemoryToggle, request: Request):
    """开关。打开后才允许自动保存与召回；关闭保留已有条目供管理。"""
    owner = _owner(request)
    _require_action(request)
    try:
        return _snapshot_response(memory.set_enabled(owner, req.enabled))
    except ValueError as exc:
        raise _error(exc) from exc


@router.delete("/api/memory")
def clear_memory(request: Request):
    """清空条目，保留开关。"""
    owner = _owner(request)
    _require_action(request)
    return _snapshot_response(memory.clear(owner))


@router.patch("/api/memory/{item_id}")
def edit_memory_item(
    item_id: Annotated[int, Path(gt=0, le=9223372036854775807)],
    req: MemoryEdit,
    request: Request,
):
    """修改一条记忆文本。"""
    owner = _owner(request)
    _require_action(request)
    try:
        return _snapshot_response(memory.edit(owner, item_id, req.text))
    except (ValueError, KeyError) as exc:
        raise _error(exc) from exc


@router.delete("/api/memory/{item_id}")
def delete_memory_item(
    item_id: Annotated[int, Path(gt=0, le=9223372036854775807)],
    request: Request,
):
    """删除一条记忆。"""
    owner = _owner(request)
    _require_action(request)
    try:
        return _snapshot_response(memory.remove(owner, item_id))
    except KeyError as exc:
        raise _error(exc) from exc
