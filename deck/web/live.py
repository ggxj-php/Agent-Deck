"""把一轮对话从 HTTP 连接上摘下来。

以前 agent 直接在 StreamingResponse 的生成器里跑：浏览器一关、App 切后台、地铁里
信号断一下，Starlette 就把生成器关掉，模型和工具跟着全停，用户回来只看到半截回复。
现在改成后台线程跑，事件先进这块小缓冲，谁连着谁订阅——断线只是少一个订阅者，
活儿照跑；重连凭 `since` 还能从断点接着收。

缓冲只在内存里，跑完留 5 分钟就丢；真正的结果早写进 SQLite 了，丢的只是中间过程。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from contextlib import nullcontext
from typing import AsyncIterator, Callable

HEARTBEAT = 10.0      # 没有新事件时多久发一次注释行（App 的读超时是 90 秒，留足余量）
KEEP_DONE = 300.0     # 跑完后再留 5 分钟，晚连上来的客户端还能把结果收全
POLL = 0.15           # 消费者多久看一次缓冲


class Turn:
    """一轮对话的缓冲区。生产者是后台线程，消费者是若干条 SSE 连接。"""

    def __init__(self, session_id: str, owner_id: int):
        self.id = uuid.uuid4().hex[:12]
        self.session_id = session_id
        self.owner_id = owner_id
        self.started = time.time()
        self.finished = 0.0
        self.ok = True
        self.error = ""
        self.cancelled = False
        self.stopped_saved = False
        self.advance_queue = False  # 仅在正常结束且历史最终保存成功后允许推进
        self.has_queue = False
        self.queue_item_id = None
        self._sealed = False
        self._chunks: list[str] = []
        self._done = False
        self._lock = threading.Lock()

    # ---- 生产者 ----

    def push(self, chunk: str) -> None:
        with self._lock:
            self._chunks.append(chunk)

    def cancel(self, on_cancel=None) -> bool:
        """请求停下：后台循环处理完手头这个事件就跳出，跟以前拔网线一个效果。"""
        with self._lock:
            if self._done or self._sealed or self.cancelled:
                return False
            self.cancelled = True
            # finish 之前通知小鱼，避免误停同会话的下一轮。
            if on_cancel:
                on_cancel()
            return True

    def seal(self) -> bool:
        """收尾开始后不再受理停止，避免正常完成与用户中断同时成立。"""
        with self._lock:
            self._sealed = True
            return self.cancelled

    def finish(self, ok: bool = True, error: str = "") -> None:
        with self._lock:
            self.ok = ok
            self.error = error
            self.finished = time.time()
            self._done = True

    # ---- 消费者 ----

    def snapshot(self, since: int) -> tuple[list[str], bool]:
        with self._lock:
            return self._chunks[max(0, since):], self._done

    def state(self) -> dict:
        with self._lock:
            return {
                "running": not self._done,
                "turn_id": self.id,
                "cancelled": self.cancelled,
                "ok": self.ok,
                "error": self.error,
                "chunks": len(self._chunks),
                "started": int(self.started),
                "finished": int(self.finished),
            }


class Hub:
    """按会话存放正在进行（以及刚跑完）的轮次。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._turns: dict[str, Turn] = {}
        self.finishing = nullcontext

    def live(self, session_id: str) -> Turn | None:
        """这个会话最近的一轮；跑完超过 KEEP_DONE 就顺手清掉。"""
        with self._lock:
            turn = self._turns.get(session_id)
            if turn and turn._done and time.time() - turn.finished > KEEP_DONE:
                self._turns.pop(session_id, None)
                return None
            return turn

    def start(self, session_id: str, owner_id: int,
              work: Callable[[Turn], None], *, after_turn_id: str | None = None) -> Turn | None:
        """起一轮。同一会话已有在跑的就返回 None（调用方回 409，别交叉写历史）。"""
        with self._lock:
            current = self._turns.get(session_id)
            if current and not current._done:
                return None
            # 在同一把锁里核对并替换上一轮。即使两台设备同时插嘴，也只接受一条。
            if after_turn_id is not None and not (
                current and current.owner_id == owner_id and current.id == after_turn_id
                and current.cancelled and current.stopped_saved and current.ok
                and time.time() - current.finished <= KEEP_DONE
            ):
                return None
            turn = Turn(session_id, owner_id)
            self._turns[session_id] = turn
        try:
            threading.Thread(target=self._run, args=(turn, work),
                             name=f"turn-{turn.id}", daemon=True).start()
        except RuntimeError:
            turn.finish(False, '无法启动回复线程')
            raise
        return turn

    def _run(self, turn: Turn, work: Callable[[Turn], None]) -> None:
        try:
            work(turn)
        except BaseException as exc:          # noqa: BLE001
            ok, error = False, f"{type(exc).__name__}: {exc}"
        else:
            ok, error = turn.ok, turn.error
        # 完成标记及后续排队消息的启动共用会话锁，避免删除或普通发送抢占交接间隙。
        with self.finishing(turn):
            turn.finish(ok, error)


hub = Hub()


async def stream_turn(turn: Turn, since: int, request) -> AsyncIterator[str]:
    """把缓冲里的内容按 SSE 吐出去，没内容就发心跳；客户端断开就退出。

    断开只是 return，后台线程完全不受影响——这正是「切后台继续跑」的关键。
    """
    index = max(0, since)
    beat = time.monotonic()
    while True:
        if await request.is_disconnected():
            return
        chunks, done = turn.snapshot(index)
        if chunks:
            index += len(chunks)
            for chunk in chunks:
                yield chunk
            beat = time.monotonic()
            continue
        if done:
            # 断线重连的客户端也要收到收尾标记，不然前端会一直等
            yield "data: [DONE]\n\n"
            return
        if time.monotonic() - beat >= HEARTBEAT:
            # 注释行：SSE 规范里就是心跳，网页端和 App 都会直接忽略
            yield ": keep-alive\n\n"
            beat = time.monotonic()
        await asyncio.sleep(POLL)
