import json

import pytest

from deck import sandbox
from deck.tools import diagram_model

pytestmark = pytest.mark.usefixtures("local_diagram_mode")


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _activity(decision_exits=2):
    edges = [{"from": "s", "to": "d"}]
    if decision_exits == 2:
        edges += [{"from": "d", "to": "a", "label": "是"}, {"from": "d", "to": "e", "label": "否"}]
    else:
        edges += [{"from": "d", "to": "a", "label": "是"}]
    return {
        "goal": "预约流程",
        "source_clauses": ["判断后处理"],
        "nodes": [
            {"id": "s", "label": "开始", "kind": "start"},
            {"id": "d", "label": "", "kind": "decision"},
            {"id": "a", "label": "处理", "kind": "action"},
            {"id": "e", "label": "结束", "kind": "end"},
        ],
        "edges": edges,
        "decisions": [
            {
                "id": "d",
                "question": "是否通过",
                "branches": [
                    {"condition": "是", "next": "a"},
                    {"condition": "否", "next": "e"},
                ],
            }
        ],
        "coverage": [{"source": "判断后处理", "target": "d"}],
    }


def test_activity_compiler():
    out = json.loads(diagram_model.diagram_model("activity", _activity()))
    assert out["ok"] is True, out
    bad = json.loads(diagram_model.diagram_model("activity", _activity(1)))
    assert bad["ok"] is False
    assert any("两条出边" in d["message"] for d in bad["diagnostics"])


def test_sequence_compiler():
    spec = {
        "goal": "登录时序",
        "source_clauses": ["用户登录", "系统返回结果"],
        "participants": ["用户", "界面", "控制器"],
        "messages": [
            {"step": 1, "from": "用户", "to": "界面", "text": "登录", "type": "call"},
            {"step": 2, "from": "界面", "to": "控制器", "text": "校验", "type": "call"},
            {
                "step": 3,
                "from": "控制器",
                "to": "界面",
                "text": "结果",
                "type": "return",
                "reply_to": 1,
            },
        ],
        "coverage": [
            {"source": "用户登录", "target": "用户"},
            {"source": "系统返回结果", "target": "message:2"},
        ],
    }
    out = json.loads(diagram_model.diagram_model("sequence", spec))
    assert out["ok"] is True, out
    assert out["c_check"]["ok"] is True


def test_structure_compiler():
    spec = {
        "goal": "登录 BCE",
        "source_clauses": ["界面发起登录", "控制器处理"],
        "classes": [
            {"id": "ui", "label": "登录界面", "kind": "boundary"},
            {"id": "ctl", "label": "登录控制器", "kind": "control"},
        ],
        "relations": [{"type": "association", "from": "ui", "to": "ctl"}],
        "coverage": [
            {"source": "界面发起登录", "target": "ui"},
            {"source": "控制器处理", "target": "ctl"},
        ],
    }
    out = json.loads(diagram_model.diagram_model("structure", spec))
    assert out["ok"] is True, out
    assert out["c_check"]["ok"] is True


def test_coverage_clause_index_and_targets():
    spec = _activity()
    spec["coverage"] = [{"clause": 0, "targets": ["s", "d", "a", "e"]}]
    out = json.loads(diagram_model.diagram_model("activity", spec))
    assert out["ok"] is True, out


def test_coverage_string_array_has_clear_error():
    spec = _activity()
    spec["coverage"] = ["判断后处理"]
    out = json.loads(diagram_model.diagram_model("activity", spec))
    assert out["ok"] is False
    assert any(d["code"] == "COV000" for d in out["diagnostics"])


def test_sequence_compiler_preserves_bce_kind():
    """spec 编译的时序图必须保留参与者 kind（BCE 画圆圈，不能全变小人）。"""
    spec = {
        "goal": "转账 BCE 时序",
        "source_clauses": ["用户发起转账", "控制类校验"],
        "participants": [
            {"id": "u", "label": "用户", "kind": "actor"},
            {"id": "b", "label": "转账界面", "kind": "boundary"},
            {"id": "c", "label": "转账控制类", "kind": "control"},
            {"id": "e", "label": "账户", "kind": "entity"},
        ],
        "messages": [
            {"step": 1, "from": "u", "to": "b", "text": "发起转账", "type": "call"},
            {"step": 2, "from": "b", "to": "c", "text": "提交", "type": "call"},
            {"step": 3, "from": "c", "to": "e", "text": "扣款", "type": "call"},
        ],
        "coverage": [
            {"source": "用户发起转账", "target": "u"},
            {"source": "控制类校验", "target": "c"},
        ],
    }
    out = json.loads(diagram_model.diagram_model("sequence", spec))
    assert out["ok"] is True, out
    kinds = {a["id"]: a["kind"] for a in out["diagram"]["actors"]}
    assert kinds == {"u": "actor", "b": "boundary", "c": "control", "e": "entity"}


def test_sequence_compiler_accepts_chinese_kind():
    spec = {
        "goal": "中文 kind",
        "source_clauses": ["用户操作"],
        "participants": [
            {"id": "u", "label": "用户", "kind": "参与者"},
            {"id": "b", "label": "界面", "kind": "边界类"},
            {"id": "c", "label": "控制", "kind": "控制类"},
            {"id": "e", "label": "实体", "kind": "实体类"},
        ],
        "messages": [
            {"step": 1, "from": "u", "to": "b", "text": "操作", "type": "call"},
            {"step": 2, "from": "b", "to": "c", "text": "处理", "type": "call"},
            {"step": 3, "from": "c", "to": "e", "text": "存", "type": "call"},
        ],
        "coverage": [{"source": "用户操作", "target": "u"}],
    }
    out = json.loads(diagram_model.diagram_model("sequence", spec))
    assert out["ok"] is True, out
    kinds = {a["id"]: a["kind"] for a in out["diagram"]["actors"]}
    assert kinds == {"u": "actor", "b": "boundary", "c": "control", "e": "entity"}


def test_sequence_compiler_rejects_unknown_kind():
    spec = {
        "goal": "坏 kind",
        "source_clauses": ["用户操作"],
        "participants": [
            {"id": "u", "label": "用户", "kind": "火星类"},
            {"id": "b", "label": "界面", "kind": "boundary"},
        ],
        "messages": [
            {"step": 1, "from": "u", "to": "b", "text": "操作", "type": "call"},
        ],
        "coverage": [{"source": "用户操作", "target": "u"}],
    }
    out = json.loads(diagram_model.diagram_model("sequence", spec))
    assert out["ok"] is False
    assert any("不认识" in d["message"] for d in out["diagnostics"])
