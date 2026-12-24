"""备用网关健康管理：体检摘除 / 复位、工具清单与提示自动跳过、直调保护。

备用机网关自己连不上时，remote_fetch / remote_browser 这两层必须从模型能看到的
一切地方退场——工具清单、系统提示、open_url 的失败提示、强制兜底选择、前台和
后台的工具直调；网关恢复后自动回来。同时：

- 一次体检失败不摘，连续第二次才摘；成功立即复位；
- 体检自己失败（HTTP 不对 / 空正文 / 非 JSON / 读超时 / 连不上）一律连续两次才摘；
- 只有真实业务 POST 撞到连接断开才立即摘，且旧探针的成功结果不能把它改回来；
- 摘除日志简短、不带地址和凭据；工具报错不带响应体 / URL / 凭据；
- 持久化配置和会话历史一律不改。
"""
import json
import threading
import time

import pytest
import requests

from deck import core, sandbox, settings, tools
from deck.tools import remote_gateway, search

EXECUTE = tools.execute

CHAIN_TEXT = "兜底顺序：**open_url → browser_open → remote_fetch → remote_browser → ultra_fetch**"
LIST_TEXT = "search_meme_wiki、remote_fetch、remote_browser、ultra_search、ultra_fetch"

WEB_SPECS = [
    {"type": "function", "function": {"name": name, "description": "x"}}
    for name in ("web_search", "open_url", "browser_open", "remote_fetch",
                 "remote_browser", "ultra_search", "ultra_fetch")
]


class _Resp:
    """requests 响应替身：只要 status_code / text。"""

    def __init__(self, status=200, text="", exc=None):
        self.status_code = status
        self.text = text
        self.exc = exc


def _http(script):
    """requests.get 替身：按脚本回放响应或异常，并记录每次请求。"""
    calls = []
    queue = list(script)

    def get(url, headers=None, timeout=None, allow_redirects=True, **_kwargs):
        calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        item = queue.pop(0) if queue else _Resp(status=200, text='{"ok": true}')
        if item.exc is not None:
            raise item.exc
        return item

    return calls, get


def _patch_http(monkeypatch, script):
    calls, get = _http(script)
    monkeypatch.setattr(remote_gateway.requests, "get", get)
    return calls


@pytest.fixture(autouse=True)
def _fresh_gateway(tmp_path, monkeypatch):
    """每个用例都从「有 token、刚启动」的干净状态开始，工具组默认全开。"""
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setenv("REMOTE_GATEWAY_TOKEN", "unit-token")
    monkeypatch.setattr(remote_gateway, "_URL", "http://gateway.test")
    remote_gateway.reset_health()
    yield
    remote_gateway.stop_monitor()
    remote_gateway.reset_health()
    monkeypatch.setattr(settings, "_cache", None)


# ---------------- 体检状态机 ----------------


def test_有token初始可用():
    assert remote_gateway.available() is True


def test_没有token就不体检也不可用(monkeypatch):
    monkeypatch.delenv("REMOTE_GATEWAY_TOKEN", raising=False)
    calls = _patch_http(monkeypatch, [])
    remote_gateway.reset_health()

    assert remote_gateway.available() is False
    assert remote_gateway.start_monitor(interval=0.01) is None
    assert calls == []

    _args, out = EXECUTE("remote_fetch", json.dumps({"url": "http://example.com/a"}))
    assert out.startswith("错误：")
    assert calls == [], "没有 token 时一次请求都不许发"


def test_体检请求自带鉴权且不许跟随重定向(monkeypatch):
    calls = _patch_http(monkeypatch, [_Resp(status=200, text='{"ok": true}')])

    assert remote_gateway.probe_once() == "ok"
    assert len(calls) == 1
    assert calls[0]["url"] == "http://gateway.test/health"
    assert calls[0]["timeout"] == 2
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["headers"]["Authorization"] == "Bearer unit-token"


def test_没有token时体检不发请求(monkeypatch):
    monkeypatch.delenv("REMOTE_GATEWAY_TOKEN", raising=False)
    calls = _patch_http(monkeypatch, [_Resp(status=200, text='{"ok": true}')])

    assert remote_gateway.probe_once() == "skip"
    assert calls == []
    assert remote_gateway.available() is False


def test_一次体检失败不摘连续第二次才摘(monkeypatch):
    _patch_http(monkeypatch, [_Resp(status=200, text=""), _Resp(status=200, text="")])

    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is True
    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is False


def test_体检成功复位(monkeypatch):
    _patch_http(
        monkeypatch,
        [
            _Resp(status=200, text=""),
            _Resp(status=200, text=""),
            _Resp(status=200, text='{"ok": true}'),
        ],
    )

    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is False
    assert remote_gateway.probe_once() == "ok"
    assert remote_gateway.available() is True


def test_体检连接异常也要连续两次才摘(monkeypatch):
    """体检自己连不上只算「这一次没查通」；真正断了要由业务 POST 撞出来。"""
    calls = _patch_http(
        monkeypatch,
        [
            _Resp(exc=requests.exceptions.ConnectionError("http://gateway.test/health 崩了")),
            _Resp(exc=requests.exceptions.ConnectionError("http://gateway.test/health 崩了")),
        ],
    )

    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is True
    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is False
    assert len(calls) == 2


@pytest.mark.parametrize(
    "failing",
    [
        _Resp(status=503, text='{"ok": true}'),
        _Resp(status=200, text=""),
        _Resp(status=200, text='{"ok": false}'),
        _Resp(status=200, text="不是 JSON"),
        _Resp(exc=requests.exceptions.ReadTimeout("读超时")),
    ],
    ids=["http-503", "空正文", "ok不是true", "非json", "读超时"],
)
def test_单次站点故障不摘(monkeypatch, failing):
    _patch_http(monkeypatch, [failing])

    assert remote_gateway.probe_once() == "fail"
    assert remote_gateway.available() is True


def test_旧探针成功不能覆盖探测过程中的断线(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow_get(url, headers=None, timeout=None, allow_redirects=True, **_kwargs):
        started.set()
        assert release.wait(5)
        return _Resp(status=200, text='{"ok": true}')

    monkeypatch.setattr(remote_gateway.requests, "get", slow_get)
    result = {}
    probe = threading.Thread(
        target=lambda: result.setdefault("outcome", remote_gateway.probe_once())
    )
    probe.start()
    try:
        assert started.wait(5)
        remote_gateway.mark_unavailable()          # 探测期间真实调用断线
        assert remote_gateway.available() is False
        release.set()
    finally:
        release.set()
        probe.join(5)

    assert result["outcome"] == "stale"
    assert remote_gateway.available() is False, "旧探针的成功结果不能把断线改回来"


def test_真实调用连接故障立即摘(monkeypatch):
    def boom(*_args, **_kwargs):
        raise requests.exceptions.ConnectionError("连不上 http://gateway.test/fetch")

    monkeypatch.setattr(remote_gateway.requests, "post", boom)

    out = remote_gateway.remote_fetch("http://example.com/a")
    assert out.startswith("错误：备用机")
    assert "http://" not in out, "报错里不能带地址"
    assert "unit-token" not in out
    assert remote_gateway.available() is False, "真实 POST 连不上要立刻摘"


def test_真实调用单站故障不摘且报错不回显响应体(monkeypatch):
    def bad(*_args, **_kwargs):
        return _Resp(status=500, text="内部地址 http://gateway.test/secret token=unit-token")

    monkeypatch.setattr(remote_gateway.requests, "post", bad)

    out = remote_gateway.remote_fetch("http://example.com/a")
    assert out.startswith("错误：备用机")
    assert "500" in out
    assert "secret" not in out and "gateway.test" not in out and "unit-token" not in out
    assert remote_gateway.available() is True


def test_摘除日志简短且不含地址(monkeypatch, capsys):
    _patch_http(
        monkeypatch,
        [
            _Resp(exc=requests.exceptions.ConnectionError("http://gateway.test/health")),
            _Resp(exc=requests.exceptions.ConnectionError("http://gateway.test/health")),
        ],
    )

    remote_gateway.probe_once()
    remote_gateway.probe_once()
    printed = capsys.readouterr().out
    assert "备用网关" in printed
    assert "gateway.test" not in printed
    assert "unit-token" not in printed


def test_首次体检结果打一行布尔日志(monkeypatch, capsys):
    _patch_http(monkeypatch, [_Resp(status=200, text='{"ok": true}')])

    thread = remote_gateway.start_monitor(interval=0.01)
    assert thread is not None
    deadline = time.monotonic() + 5
    printed = ""
    while time.monotonic() < deadline:
        printed += capsys.readouterr().out
        if "首次健康检查" in printed:
            break
        time.sleep(0.01)
    remote_gateway.stop_monitor()

    assert "首次健康检查" in printed
    assert "gateway.test" not in printed
    assert "unit-token" not in printed


def test_网关返回结构畸形也不炸(monkeypatch):
    """网关回了非字典 / 非字符串字段：只当没抓到正文，不许抛异常。"""
    for payload in (
        ["不是字典"],
        {"text": 12345, "title": None, "url": 7},
        {"text": {"nested": 1}},
    ):
        def post(_url, json=None, headers=None, timeout=None, allow_redirects=True, _p=payload):
            resp = _Resp(status=200, text="")
            resp.payload = _p
            resp.json = lambda _p=_p: _p
            return resp

        monkeypatch.setattr(remote_gateway.requests, "post", post)
        out = remote_gateway.remote_fetch("http://example.com/a")
        assert isinstance(out, str)
        assert not out.startswith("错误：备用机 fetch 调用失败"), out


def test_后台体检线程立即跑一次(monkeypatch):
    calls = _patch_http(monkeypatch, [])

    thread = remote_gateway.start_monitor(interval=0.01)
    assert thread is not None
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    remote_gateway.stop_monitor()

    assert calls, "启动后应该立刻体检一次，不用等 30 秒"
    assert thread.is_alive() is False


# ---------------- 工具清单 / 提示 / 直调 ----------------


def _spec_names():
    return {spec["function"]["name"] for spec in tools.active_specs()}


def _shared_desc(name):
    return next(
        spec["function"]["description"]
        for spec in tools.TOOLS
        if spec["function"]["name"] == name
    )


def test_不可用时工具清单跳过两层(monkeypatch):
    remote_gateway.mark_unavailable()

    specs = {spec["function"]["name"]: spec for spec in tools.active_specs()}
    assert "remote_fetch" not in specs
    assert "remote_browser" not in specs
    assert "open_url" in specs and "ultra_fetch" in specs, "别把别的层一起摘了"

    desc = specs["ultra_fetch"]["function"]["description"]
    assert "remote_fetch" not in desc and "remote_browser" not in desc
    assert "open_url" in desc
    # 共享 specs 不能被改脏
    assert "remote_fetch" in _shared_desc("ultra_fetch")


def test_工具组关掉时也不受影响(monkeypatch):
    """网关正常、但后台关掉「联网」组：那组工具照旧不给，跟体检无关。"""
    keep = [name for name in tools.TOOL_GROUPS if name != "web"]
    settings.set_tool_groups(keep)

    names = _spec_names()
    assert "remote_fetch" not in names and "open_url" not in names
    _args, out = EXECUTE("remote_fetch", json.dumps({"url": "http://example.com/a"}))
    assert "关掉" in out


def test_体检成功后工具自动回来(monkeypatch):
    remote_gateway.mark_unavailable()
    assert "remote_fetch" not in _spec_names()

    _patch_http(monkeypatch, [_Resp(status=200, text='{"ok": true}')])
    assert remote_gateway.probe_once() == "ok"

    assert "remote_fetch" in _spec_names()
    assert "remote_browser" in _spec_names()


def test_不可用时前台后台直调都被拦(monkeypatch):
    remote_gateway.mark_unavailable()
    posted = []
    monkeypatch.setattr(
        remote_gateway.requests, "post",
        lambda *a, **k: posted.append(a) or _Resp(status=200, text='{"text": "x"}'),
    )

    for raw in (
        json.dumps({"url": "http://example.com/a"}),
        json.dumps({"url": "http://example.com/a", "background": True}),
    ):
        for name in ("remote_fetch", "remote_browser"):
            _args, out = EXECUTE(name, raw)
            assert out.startswith("错误：")
            assert "不可用" in out
            assert "job_id" not in out

    assert posted == [], "被摘掉了就不能真的发请求，后台也不行"


def test_提示文本里的两层被剥掉(monkeypatch):
    remote_gateway.mark_unavailable()

    out = remote_gateway.filter_text(CHAIN_TEXT + "\n" + LIST_TEXT)
    assert "remote_fetch" not in out
    assert "remote_browser" not in out
    assert "open_url → browser_open → ultra_fetch" in out
    assert "search_meme_wiki、ultra_search" in out

    remote_gateway.reset_health()
    assert remote_gateway.filter_text(CHAIN_TEXT) == CHAIN_TEXT


def test_open_url失败提示跳过不可用层(monkeypatch):
    monkeypatch.setattr(search, "_open_url_direct", lambda *a, **k: "打不开这个链接：HTTP 502")
    monkeypatch.setattr(tools, "is_enabled", lambda name: True)

    remote_gateway.mark_unavailable()
    out = search.open_url("http://example.com/a")
    assert "browser_open" in out and "ultra_fetch" in out
    assert "remote_fetch" not in out and "remote_browser" not in out

    remote_gateway.reset_health()
    out2 = search.open_url("http://example.com/a")
    assert "remote_fetch" in out2 and "remote_browser" in out2


# ---------------- 真实 ask_stream 循环 ----------------


class _FakeLLM:
    """按顺序吐预设回复，并记录每次请求收到的 messages / tools / tool_choice。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, tools=None, model="", **kwargs):
        self.calls.append(
            {
                "messages": [dict(m) if isinstance(m, dict) else m for m in messages],
                "tools": list(tools or []),
                "tool_choice": kwargs.get("tool_choice"),
            }
        )
        reply = self.replies.pop(0)

        def stream():
            if reply.get("content"):
                yield "content", reply["content"]
            yield "finish", "stop"
            yield "message", reply

        return stream()


class _Store:
    def __init__(self):
        self.data = {}

    def get(self, kind, default=None):
        return self.data.get(kind, default)

    def set(self, kind, value):
        self.data[kind] = value
        return value

    def delete(self, kind):
        self.data.pop(kind, None)


def _tool(name, arguments="{}"):
    return {
        "id": f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _round(content, *calls):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = list(calls)
    return message


@pytest.fixture
def loop_env(monkeypatch):
    """core 循环的最小替身环境（沿用 test_fuse_execution 的做法）。"""
    import types

    monkeypatch.setattr(core, "state_store", _Store())
    monkeypatch.setattr(
        core,
        "settings",
        types.SimpleNamespace(
            system_prompt=lambda: CHAIN_TEXT,
            model_for=lambda vision=False: "fake-model",
            key_for=lambda vision=False: "fake-key",
            base_url_for=lambda vision=False: "",
            context_limit=lambda: 100000,
        ),
    )
    monkeypatch.setattr(
        core,
        "context",
        types.SimpleNamespace(
            estimate=lambda messages: 10,
            usage=lambda messages, limit, compress_at=None: {},
            compress_if_needed=lambda messages, limit=None, keep_recent=None, force=False: None,
            offload_images_before_today=lambda messages, cutoff=None: 0,
            apply_image_budget=lambda messages: (messages, 0),
        ),
    )
    monkeypatch.setattr(
        core,
        "ratelimit",
        types.SimpleNamespace(
            plan=lambda tokens, budget=None: 0.0,
            acquire=lambda tokens, budget=None, max_wait=15.0: 0.0,
            record=lambda tokens: None,
            used=lambda: 0.0,
        ),
    )
    monkeypatch.setattr(core, "usage_mod", types.SimpleNamespace(record=lambda **kwargs: None))
    monkeypatch.setattr(
        core,
        "browser_mod",
        types.SimpleNamespace(
            manager=lambda: types.SimpleNamespace(reset_steps=lambda *a, **k: None)
        ),
    )
    monkeypatch.setattr(core, "kb_router", types.SimpleNamespace(route=lambda text: None))
    monkeypatch.setattr(
        core,
        "skill_router",
        types.SimpleNamespace(route=lambda text: None, match=lambda text: None, MAX_SKILL_CHARS=14000),
    )
    monkeypatch.setattr(core.download_tool, "set_owner", lambda *a, **k: None)
    monkeypatch.setattr(core.video_mod, "set_owner", lambda *a, **k: None)
    monkeypatch.setattr(core.skills, "enabled_skills", lambda: [])
    monkeypatch.setattr(
        core.skills,
        "load",
        lambda name: (_ for _ in ()).throw(ValueError(f"没有这个技能：{name}")),
    )
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 99)
    monkeypatch.setattr(core, "TURN_TRIAL_ROUNDS", 99)
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 99)
    sandbox.set_owner("gateway_health_test")
    sandbox.set_session("s")
    yield
    sandbox.set_owner(None)
    sandbox.set_session(None)


def _run_agent(monkeypatch, replies, spec_names=(), failing=("open_url", "browser_open"),
               on_fail=None):
    llm = _FakeLLM(replies)
    specs = [
        {"type": "function", "function": {"name": name, "description": "x", "parameters": {}}}
        for name in spec_names
    ]
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): [dict(spec) for spec in specs])

    def fake_execute(name, arguments):
        # 真实 execute 会把解析后的参数回传：兜底要靠这里的 url 才能继续往下走。
        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        if not isinstance(args, dict):
            args = {}
        if name in failing:
            if on_fail is not None:
                on_fail(name)
            if name == "open_url":
                # open_url 的失败判定看的是这句「还没结束：按兜底链路」。
                return args, (
                    "打不开这个链接：HTTP 502\n\n"
                    "（还没结束：按兜底链路继续试下一层；不要只因为 open_url 失败就说打不开。）"
                )
            return args, f"错误：{name} 打不开这个链接"
        return args, f"{name} 结果"

    monkeypatch.setattr(core, "execute", fake_execute)
    agent = core.DeckAgent(owner="gateway_health_test", session_id="s")
    events = list(agent.ask_stream("打开这个网址"))
    return agent, llm, events


def test_兜底强制选择跳过被摘掉的两层(loop_env, monkeypatch):
    replies = [
        _round("先打开", _tool("open_url", '{"url": "http://example.com/x"}')),
        _round("再换浏览器", _tool("browser_open", '{"url": "http://example.com/x"}')),
        _round("完成"),
    ]
    remote_gateway.mark_unavailable()
    _agent, llm, _events = _run_agent(monkeypatch, replies, spec_names=[
        "open_url", "browser_open", "remote_fetch", "remote_browser", "ultra_fetch"])

    forced = [call["tool_choice"]["function"]["name"] for call in llm.calls[1:] if call["tool_choice"]]
    assert forced == ["browser_open", "ultra_fetch"], "被摘掉的两层不能出现在强制兜底里"


def test_网关正常时兜底仍按原顺序(loop_env, monkeypatch):
    replies = [
        _round("先打开", _tool("open_url", '{"url": "http://example.com/x"}')),
        _round("再换浏览器", _tool("browser_open", '{"url": "http://example.com/x"}')),
        _round("完成"),
    ]
    _agent, llm, _events = _run_agent(monkeypatch, replies, spec_names=[
        "open_url", "browser_open", "remote_fetch", "remote_browser", "ultra_fetch"])

    forced = [call["tool_choice"]["function"]["name"] for call in llm.calls[1:] if call["tool_choice"]]
    assert forced == ["browser_open", "remote_fetch"], "网关正常时链路不许被改"


def test_关掉付费组时不强制付费兜底(loop_env, monkeypatch):
    replies = [
        _round("先打开", _tool("open_url", '{"url": "http://example.com/x"}')),
        _round("再换浏览器", _tool("browser_open", '{"url": "http://example.com/x"}')),
        _round("完成"),
    ]
    remote_gateway.mark_unavailable()
    _agent, llm, _events = _run_agent(monkeypatch, replies, spec_names=[
        "open_url", "browser_open"])

    forced = [call["tool_choice"]["function"]["name"] for call in llm.calls[1:] if call["tool_choice"]]
    assert forced == ["browser_open"]
    assert llm.calls[-1]["tool_choice"] is None, "没有可用的下一层就不要硬塞"


def test_真实POST断线后仍按原始链路兜到付费层(loop_env, monkeypatch):
    """remote_fetch 执行时才断线 → 它自己当场被摘掉，但下一轮必须继续走到 ultra_fetch。"""
    replies = [
        _round("先用备用机抓", _tool("remote_fetch", '{"url": "http://example.com/x"}')),
        _round("完成"),
    ]
    _agent, llm, _events = _run_agent(
        monkeypatch,
        replies,
        spec_names=["open_url", "remote_fetch", "remote_browser", "ultra_fetch"],
        failing=("remote_fetch",),
        on_fail=lambda _name: remote_gateway.mark_unavailable(),
    )

    assert remote_gateway.available() is False
    assert llm.calls[1]["tool_choice"]["function"]["name"] == "ultra_fetch"


def test_空工具清单的兜底链路为空():
    assert core._url_fallback_chain([]) == ()
    assert "open_url" in core._url_fallback_chain(None)


def test_每轮系统提示跳过两层但历史不动(loop_env, monkeypatch):
    replies = [_round("直接回答")]
    remote_gateway.mark_unavailable()
    agent, llm, _events = _run_agent(monkeypatch, replies, spec_names=["open_url"])

    sent = llm.calls[0]["messages"][0]["content"]
    assert "remote_fetch" not in sent and "remote_browser" not in sent
    assert "ultra_fetch" in sent, "别的层要留着"
    assert "备用" in sent, "要明确告诉模型这一层现在没有"
    assert agent.messages[0]["content"] == CHAIN_TEXT, "会话历史 / 持久化配置不许改"


def test_网关正常时系统提示保持原样(loop_env, monkeypatch):
    replies = [_round("直接回答")]
    _agent, llm, _events = _run_agent(monkeypatch, replies, spec_names=["open_url"])

    sent = llm.calls[0]["messages"][0]["content"]
    assert "remote_fetch" in sent and "remote_browser" in sent
