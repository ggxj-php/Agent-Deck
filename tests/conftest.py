"""pytest 入口：把仓库根目录塞进 sys.path，测试里才能 import deck。

另外，render 的 PNG 栅格化跑在 ``png-<id>`` 守护线程里；如果 pytest 退出时它们还
卡在 Chromium 里，解释器关停阶段会在 C 层直接 segfault。所以会话收尾统一等这些
线程跑完（只等本项目的 png- 线程，共用一个有界总时长）。
"""
import os
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 等 png- 线程的总预算（秒）：所有线程共享这一个上限，不会一个个各等一遍
PNG_THREAD_TIMEOUT = 180.0


@pytest.fixture
def local_diagram_mode(monkeypatch):
    """绘图模型单测模拟本地 CLI，不继承 CI 服务环境；隔离路径由 test_isolated_diagram 单测。"""
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("TAFFY_EXEC_MODE", raising=False)


def _png_threads():
    """只挑本项目 render 起的 png-<id> 截图线程，别的线程一概不管。"""
    return [t for t in threading.enumerate() if t.name.startswith("png-")]


def _wait_png_threads(timeout: float = PNG_THREAD_TIMEOUT):
    """等所有 png- 线程退出，返回超时后仍在跑的名字（已排序）。"""
    deadline = time.monotonic() + timeout
    pending = _png_threads()
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        pending[0].join(remaining)
        pending = _png_threads()
    return sorted(t.name for t in _png_threads() if t.is_alive())


def pytest_sessionfinish(session, exitstatus):
    """测试会话收尾：等截图线程结束。

    线程在超时内没结束就明确报错并让本次 pytest 失败；但如果测试本来就已经
    失败，保留原来的失败结果，不覆盖。
    """
    stuck = _wait_png_threads()
    if not stuck:
        return
    msg = (
        f"仍有 {len(stuck)} 个 png- 截图线程在 {PNG_THREAD_TIMEOUT:.0f}s 内没有结束，"
        f"继续退出可能 segfault：{', '.join(stuck)}"
    )
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"ERROR: {msg}", red=True)
    else:
        print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
