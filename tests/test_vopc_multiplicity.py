"""VOPC 结构图：实体—实体关系缺多重性时，draw_diagram 要回 warning 提醒。"""

import json

import pytest

from deck import sandbox
from deck.tools import diagram


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _data(with_cards: bool):
    edge = {"from": "e1", "to": "e2", "label": "产生"}
    if with_cards:
        edge.update({"from_card": "1", "to_card": "*"})
    return {
        "style": "structure",
        "nodes": [
            {"id": "b1", "label": "界面", "kind": "boundary"},
            {"id": "c1", "label": "控制", "kind": "control"},
            {"id": "e1", "label": "账户", "kind": "entity"},
            {"id": "e2", "label": "记录", "kind": "entity"},
        ],
        "edges": [{"from": "b1", "to": "c1"}, {"from": "c1", "to": "e1"}, edge],
    }


def test_missing_multiplicity_warns():
    sandbox.set_owner("vopc_mult_test")
    sandbox.set_session("s")
    out = json.loads(diagram.draw_diagram("vopc", data=_data(False), title="缺多重性"))
    assert out.get("ok") is True
    assert "缺少多重性" in str(out.get("warning") or "")


def test_with_multiplicity_no_warning():
    sandbox.set_owner("vopc_mult_test")
    sandbox.set_session("s")
    out = json.loads(diagram.draw_diagram("vopc", data=_data(True), title="有多重性"))
    assert out.get("ok") is True
    assert "缺少多重性" not in str(out.get("warning") or "")
