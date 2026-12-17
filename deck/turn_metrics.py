"""每轮主模型观测采集器：装饰 ask_stream，事件透传、close 传播、统计故障隔离。

core 在请求前 / 收到 usage / 工具开始时调 request_started / usage_received /
tool_started；ContextVar 每次 next 前设、yield 前复位，生成器交错不串。
"""
import contextvars
import functools
import time

from . import observability

_CURRENT = contextvars.ContextVar("taffy_turn_metrics", default=None)
_TOKEN_FIELDS = {"prompt": "prompt_tokens", "completion": "completion_tokens",
                 "cached": "cached_tokens"}


def _safe(call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except Exception:  # noqa: BLE001 - 统计失败绝不能影响生成
        pass


def _int(value):
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if ok else None


def _tokens(usage):
    usage = usage if isinstance(usage, dict) else {}
    out = {}
    for name, key in _TOKEN_FIELDS.items():
        value = usage.get(key)
        if name == "cached" and value is None:      # DeepSeek 的缓存字段名
            value = usage.get("prompt_cache_hit_tokens")
        if _int(value) is not None:
            out[name] = value
    return out


def _system_chars(messages):
    for message in messages if isinstance(messages, (list, tuple)) else ():
        if isinstance(message, dict) and message.get("role") == "system":
            content = message.get("content")
            return len(content) if isinstance(content, str) else None


class _Turn:
    def __init__(self):
        self.started = time.monotonic()
        self.first_at = self.skill = self.skill_source = self.prompt_chars = None
        self.rounds, self.inflight = 0, False
        self.tools, self.pending = {}, {}
        self.status = "ok"
        self.done = False
        self.sums = dict.fromkeys(_TOKEN_FIELDS, 0)
        self.known = dict.fromkeys(_TOKEN_FIELDS, True)

    def begin(self, messages, skill, source):
        if self.inflight:
            self.flush()
        self.inflight = True
        self.rounds += 1
        if self.rounds == 1:
            self.prompt_chars = _system_chars(messages)
        if self.skill is None and skill:
            self.skill, self.skill_source = skill, source

    def usage(self, usage):
        self.pending.update(_tokens(usage))

    def tool(self, name):
        self.tools[name] = self.tools.get(name, 0) + 1

    def flush(self):
        if not self.inflight:
            return
        self.inflight = False
        for name, total in self.sums.items():
            value = self.pending.get(name)
            self.sums[name] = total + (value or 0)
            self.known[name] = self.known[name] and value is not None
        self.pending = {}

    def feed(self, event):
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "done":
            # 收到 done 说明这一轮业务上已经结束了，调用者随后直接 close 也算 ok。
            self.done = True
        elif kind == "error":
            self.status = "error"
        elif kind == "content" and self.first_at is None:
            text = event.get("text")
            if isinstance(text, str) and text:
                self.first_at = time.monotonic()

    def finish(self, status):
        if status == "error":
            self.status = status
        elif status == "cancelled" and self.status == "ok" and not self.done:
            # 没收到 done 就被 close：这一轮确实被取消了。
            # 收到过 done 的只是调用者收尾 close，按 ok 记，不冤枉成取消。
            self.status = status
        self.flush()
        first = None if self.first_at is None else (self.first_at - self.started) * 1000
        sums, known = self.sums, self.known
        if self.rounds == 0:
            # 一次主模型请求都没发出：token 全记未知，不拿 0 假装已知。
            known = dict.fromkeys(_TOKEN_FIELDS, False)
        _safe(
            observability.record_turn,
            elapsed_ms=(time.monotonic() - self.started) * 1000,
            first_token_ms=first,
            prompt_tokens=sums["prompt"] if known["prompt"] else None,
            completion_tokens=sums["completion"] if known["completion"] else None,
            cached_tokens=sums["cached"] if known["cached"] else None,
            rounds=self.rounds, skill=self.skill, skill_source=self.skill_source,
            prompt_chars=self.prompt_chars, tools=dict(self.tools),
            status=self.status,
        )


def observe_turn(func):
    """包住生成器函数：事件原样 yield，close / 异常都传给内层。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        inner = func(*args, **kwargs)
        turn, status = _Turn(), None
        try:
            while True:
                token = _CURRENT.set(turn)
                try:
                    event = next(inner)
                except StopIteration:
                    status = "ok"
                    return
                except BaseException as exc:
                    status = "cancelled" if isinstance(exc, GeneratorExit) else "error"
                    raise
                finally:
                    _CURRENT.reset(token)
                _safe(turn.feed, event)
                yield event
        finally:
            try:
                inner.close()
            finally:
                # 内层 close 抛的异常往上抛（不吞），但统计一定要落，所以放 finally。
                _safe(turn.finish, status or "cancelled")
    return wrapper


def _apply(method, *args):
    turn = _CURRENT.get()
    if turn is not None:
        _safe(getattr(turn, method), *args)


def request_started(sent_messages, skill_name=None, skill_source=None):
    """主模型请求前调一次：累计请求次数；首次请求记系统提示字符数和技能。"""
    _apply("begin", sent_messages, skill_name, skill_source)


def usage_received(usage_dict):
    """拿到本次请求的 usage 后调；缺的字段留空，结束时记 None。"""
    _apply("usage", usage_dict)


def tool_started(name):
    """工具真正开始执行时调一次（只按明确调用计数）。"""
    _apply("tool", name)
