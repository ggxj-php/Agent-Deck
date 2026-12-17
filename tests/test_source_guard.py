import pytest

from deck import sandbox, state_store
from deck.tools import source_guard


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def test_source_clauses_only_append():
    sandbox.set_owner("source_guard_test")
    sandbox.set_session("s")
    state_store.delete("source_clauses")


def test_peek_does_not_write_and_commit_is_explicit():
    sandbox.set_owner("source_guard_test2")
    sandbox.set_session("s2")
    state_store.delete("source_clauses")
    # 首次 peek 不落库
    eff, d = source_guard.peek("g", ["X", "Y"])
    assert eff == ["X", "Y"] and not d
    # 没提交过，所以改措辞不会被 SRC001 拦住
    eff2, d2 = source_guard.peek("g", ["X", "Y改"])
    assert not d2 and eff2 == ["X", "Y改"]
    source_guard.commit("g", eff2)
    # commit 之后只允许追加
    eff3, d3 = source_guard.peek("g", ["X", "Y改", "Z"])
    assert not d3 and eff3 == ["X", "Y改", "Z"]
    eff4, d4 = source_guard.peek("g", ["X"])
    assert eff4 == ["X", "Y改"] and d4 and d4[0]["code"] == "SRC001"
    state_store.delete("source_clauses")
    eff, d = source_guard.lock("t", ["A", "B"])
    assert eff == ["A", "B"] and not d
    eff, d = source_guard.lock("t", ["A"])
    assert eff == ["A", "B"] and d and d[0]["code"] == "SRC001"
    eff, d = source_guard.lock("t", ["A", "B", "C"])
    assert eff == ["A", "B", "C"] and not d
    eff, d = source_guard.lock("t", [])
    assert eff == ["A", "B", "C"] and not d
    state_store.delete("source_clauses")
