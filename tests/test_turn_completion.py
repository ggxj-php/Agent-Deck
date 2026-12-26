"""用真实的模型流解析和 DeckAgent 循环验证哪些结尾会暂停队列。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_fuse_execution

from deck import core, llm

_restore_sandbox = test_fuse_execution._restore_sandbox
env = test_fuse_execution.env


def _stream(finish, *, text=None, arguments=None):
    calls = None
    if arguments is not None:
        function = SimpleNamespace(name='list_files', arguments=arguments)
        calls = [SimpleNamespace(index=0, id='call_1', type='function', function=function)]
    delta = SimpleNamespace(reasoning_content=None, content=text, tool_calls=calls)
    yield SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=None)])
    if finish is not None:
        yield SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=None, finish_reason=finish)])
        usage = SimpleNamespace(prompt_tokens=20, completion_tokens=5)
        yield SimpleNamespace(usage=usage, choices=[])


@pytest.fixture
def run_turn(monkeypatch, env):
    monkeypatch.setattr(core, 'active_specs', lambda extra=(): [])
    monkeypatch.setattr(llm, 'usage_mod', core.usage_mod)
    monkeypatch.setattr(llm.settings, 'remember_model', lambda model: None)
    monkeypatch.setattr(llm.settings, 'chat_base_url', lambda: 'https://model.invalid')
    client = Mock()
    monkeypatch.setattr(llm, '_client', lambda key, base: client)

    def run(first):
        # 额外提供一次正常回复，防止误进下一轮后因假数据耗尽而产生假阳性。
        create = client.chat.completions.create
        create.side_effect = [first, _stream('stop', text='完成')]
        agent = core.DeckAgent(owner='turn_completion_test', session_id='s')
        events = list(agent.ask_stream('看一下文件'))
        return SimpleNamespace(events=[e['type'] for e in events], cut_off=agent.cut_off,
                               requests=create.call_count, executed=env.recorder.executed)

    return run


def _assert_paused(turn):
    assert {'cut', 'error'}.intersection(turn.events), turn.events
    assert turn.cut_off is True
    assert turn.requests == 1


@pytest.mark.parametrize('finish', [None, 'content_filter', 'insufficient_system_resource'])
def test_partial_answer_without_normal_finish_pauses(run_turn, finish):
    _assert_paused(run_turn(_stream(finish, text='回答了一半')))


def test_length_pauses_before_todo_reminder_can_mask_truncation(run_turn, env):
    env.store.set('todo', [{'content': '检查文件', 'status': 'in_progress'}])
    _assert_paused(run_turn(_stream('length', text='回答了一半')))


@pytest.mark.parametrize('finish', [None, 'length'])
def test_truncated_tool_arguments_never_execute(run_turn, finish):
    turn = run_turn(_stream(finish, arguments='{"path":"'))
    assert turn.executed == []
    assert 'tool_start' not in turn.events
    _assert_paused(turn)


def test_exhausted_tool_rounds_pause_after_last_tool(monkeypatch, run_turn):
    monkeypatch.setattr(core, 'MAX_ROUNDS', 1)
    turn = run_turn(_stream('tool_calls', arguments='{"path":"."}'))
    assert turn.executed == ['list_files']
    _assert_paused(turn)


def test_complete_tool_call_then_stop_with_usage_finishes_normally(run_turn):
    turn = run_turn(_stream('tool_calls', arguments='{"path":"."}'))
    assert turn.executed == ['list_files']
    assert turn.requests == 2
    assert 'done' in turn.events and not {'cut', 'error'}.intersection(turn.events)
    assert turn.cut_off is False
