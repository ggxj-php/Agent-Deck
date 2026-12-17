"""draw_diagram 自动路由：软件工程图常见写法（中文别名 / UML 前缀 / 英文）应正确分派。"""
import json

import pytest

from deck import sandbox
from deck.tools import diagram


@pytest.fixture(autouse=True)
def _sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    sandbox.set_owner("alias_test")
    sandbox.set_session("s")
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _ok(out):
    return json.loads(out)


def _activity_data():
    return {
        "lanes": ["A"],
        "nodes": [
            {"id": "s", "kind": "start", "lane": "A"},
            {"id": "a1", "kind": "action", "label": "做事", "lane": "A"},
            {"id": "e", "kind": "end", "lane": "A"},
        ],
        "edges": [{"from": "s", "to": "a1"}, {"from": "a1", "to": "e"}],
    }


def _sequence_data():
    return {
        "actors": [
            {"id": "u", "label": "申请人", "kind": "actor"},
            {"id": "b", "label": "申请界面", "kind": "boundary"},
        ],
        "messages": [
            {"from": "u", "to": "b", "text": "提交申请"},
            {"from": "b", "to": "u", "text": "保存成功", "dashed": True},
        ],
    }


def _vopc_data():
    return {
        "nodes": [
            {"id": "b1", "label": "申请界面", "kind": "boundary"},
            {"id": "c1", "label": "申请控制", "kind": "control"},
            {"id": "e1", "label": "用车申请", "kind": "entity"},
        ],
        "edges": [{"from": "b1", "to": "c1"}, {"from": "c1", "to": "e1"}],
    }


def _pert_data():
    return {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 5},
            {"name": "B", "from": "1", "to": "3", "duration": 2},
            {"name": "C", "from": "2", "to": "3", "duration": 2},
        ],
    }


@pytest.mark.parametrize(
    "kind,data",
    [
        ("顺序图", _sequence_data()),
        ("序列图", _sequence_data()),
        ("UML 时序图", _sequence_data()),
        ("类图", _vopc_data()),
        ("分析类结构图", _vopc_data()),
        ("UML 活动图", _activity_data()),
        ("uml活动图", _activity_data()),
        ("网络计划", _pert_data()),
        ("PERT 网络图", _pert_data()),
    ],
)
def test_aliases_route_to_correct_kind(kind, data):
    out = _ok(diagram.draw_diagram(kind, data=data, title="别名路由"))
    assert out.get("ok") is True, out.get("error")


def test_unknown_kind_has_clear_error():
    out = _ok(diagram.draw_diagram("火星图", data=_activity_data(), title="未知类型"))
    assert "不认识的图类型" in str(out.get("error"))
