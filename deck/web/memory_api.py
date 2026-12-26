"""长期记忆的 REST 管理：/api/memory。

只服务登录用户本人，账号身份**只从 request.state.user 取**（app.py 的 require_login
已经解析好），请求体 / 查询参数里的 owner 一概不认。所有写操作都要求自定义头
`X-Memory-Action: 1`：跨站表单 / 简单请求带不了这个头，等于给 Cookie 鉴权再加一层
CSRF 闸；同时响应一律 no-store，记忆内容别留在浏览器 / 代理缓存里。

跨标签换账号也要安全：GET / 写成功的响应会带 `X-Memory-Scope`，它是登录 cookie 值的
HMAC（只回摘要，不回原始 cookie）；写请求必须原样带回来，跟当前登录会话对不上
（换了账号、旧标签页）就 412。这样「甲打开的弹窗点清空」不可能删到乙的数据。

管理接口只回 snapshot（{enabled, revision, items:[{id, text}]}），不暴露向量和来源。
别人的条目与「不存在」一律 404，不泄露 ID 归属。写操作全部返回最新 snapshot。
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictInt

from .. import auth, conversation, memory, memory_growth, memory_trace, store

router = APIRouter()

# 记忆内容是用户隐私：任何响应都不许被缓存。
_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
}

_ACTION_HEADER = "x-memory-action"
_SCOPE_HEADER = "X-Memory-Scope"
_SCOPE_KEY = b"taffy-memory-v1"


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
        raise HTTPException(status_code=400, detail="写请求缺少 X-Memory-Action: 1")


def _login_token(request):
    """当前登录 cookie 的原始值；只用来算 scope，绝不回给前端。"""
    return request.cookies.get(auth.COOKIE_NAME) or ""


def _scope_for(token):
    """把登录会话映射成不可逆的 scope：换账号 / 换 token 就变，别人算不出来。"""
    return hmac.new(token.encode("utf-8"), _SCOPE_KEY, "sha256").hexdigest()


def _session_scope(request):
    """没登录 / 没有登录 cookie 就没有 scope（401）。"""
    token = _login_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="登录会话无效")
    return _scope_for(token)


def _require_scope(request):
    """写请求必须带回本次登录会话的 scope；缺失或不符（旧标签页）一律 412。"""
    expected = _session_scope(request)
    provided = (request.headers.get(_SCOPE_HEADER) or "").strip()
    # 按字节做常数时间比较：头里混进非 ASCII 时 compare_digest(str) 会直接 TypeError
    if not hmac.compare_digest(expected.encode("ascii"), provided.encode("utf-8", "replace")):
        raise HTTPException(status_code=412, detail="登录会话已变化，请重新打开记忆管理")
    return expected


def _snapshot_response(data, scope):
    """写操作都返回最新 snapshot（dict）；统一挂 no-store。"""
    headers = dict(_NO_STORE)
    headers[_SCOPE_HEADER] = scope
    return JSONResponse(content=data, headers=headers)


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
    owner = _owner(request)
    scope = _session_scope(request)
    return _snapshot_response(memory.snapshot(owner), scope)


@router.put("/api/memory")
def put_memory(req: MemoryToggle, request: Request):
    """开关。打开后才允许自动保存与召回；关闭保留已有条目供管理。"""
    owner = _owner(request)
    _require_action(request)
    scope = _require_scope(request)
    try:
        return _snapshot_response(memory.set_enabled(owner, req.enabled), scope)
    except ValueError as exc:
        raise _error(exc) from exc


@router.delete("/api/memory")
def clear_memory(request: Request):
    """清空条目，保留开关。"""
    owner = _owner(request)
    _require_action(request)
    scope = _require_scope(request)
    return _snapshot_response(memory.clear(owner), scope)


class GrowthReview(BaseModel):
    days: StrictInt


@router.get("/api/memory/growth")
def get_growth(request: Request):
    owner = _owner(request)
    scope = _session_scope(request)
    return _snapshot_response(memory_growth.snapshot(owner), scope)


def _growth_action(request, action, *args):
    owner = _owner(request)
    _require_action(request)
    scope = _require_scope(request)
    try:
        return _snapshot_response(action(owner, *args), scope)
    except (ValueError, KeyError) as exc:
        raise _error(exc) from exc


@router.post("/api/memory/growth/review")
def review_growth(req: GrowthReview, request: Request):
    return _growth_action(request, memory_growth.review, req.days)


class GrowthConfirm(BaseModel):
    ids: list[StrictInt]


@router.post("/api/memory/growth/confirm")
def confirm_growth(req: GrowthConfirm, request: Request):
    return _growth_action(request, memory_growth.confirm, req.ids)


GrowthID = Annotated[int, Path(gt=0, le=9223372036854775807)]


@router.get("/api/sessions/{sid}/messages/{mid}/memories")
def answer_memories(sid: str, mid: GrowthID, request: Request):
    """只解析本人可见回答的来源，不向客户端暴露内部标识。"""
    owner = _owner(request)
    scope = _session_scope(request)
    msg = conversation.message(owner, sid, mid)
    if not msg or msg.get("role") != "assistant" or not store.display([msg]):
        raise HTTPException(status_code=404, detail="找不到这条回答", headers=_NO_STORE)
    items = memory_trace.current_items(owner, msg.get("_memory_refs"))
    return _snapshot_response({"items": items}, scope)


@router.patch("/api/memory/growth/{item_id}")
def edit_growth(item_id: GrowthID, req: MemoryEdit, request: Request):
    return _growth_action(request, memory_growth.change, item_id, req.text)


@router.delete("/api/memory/growth/{item_id}")
def delete_growth(item_id: GrowthID, request: Request):
    return _growth_action(request, memory_growth.change, item_id)


@router.patch("/api/memory/{item_id}")
def edit_memory_item(
    item_id: Annotated[int, Path(gt=0, le=9223372036854775807)],
    req: MemoryEdit,
    request: Request,
):
    """修改一条记忆文本。"""
    owner = _owner(request)
    _require_action(request)
    scope = _require_scope(request)
    try:
        return _snapshot_response(memory.edit(owner, item_id, req.text), scope)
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
    scope = _require_scope(request)
    try:
        return _snapshot_response(memory.remove(owner, item_id), scope)
    except KeyError as exc:
        raise _error(exc) from exc
