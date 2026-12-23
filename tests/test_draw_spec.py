import json

import pytest

from deck import sandbox
from deck.tools import diagram

pytestmark = pytest.mark.usefixtures("local_diagram_mode")


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def test_draw_diagram_spec_one_call():
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    spec = {
        "source_id": "draw-spec",
        "goal": "是否通过",
        "lanes": ["申请人"],
        "source_clauses": ["判断后处理"],
        "nodes": [
            {"id": "s", "kind": "start", "label": "开始"},
            {"id": "d", "kind": "decision"},
            {"id": "a", "kind": "action", "label": "处理"},
            {"id": "e", "kind": "end"},
        ],
        "edges": [
            {"from": "s", "to": "d"},
            {"from": "d", "to": "a", "label": "是"},
            {"from": "d", "to": "e", "label": "否"},
            {"from": "a", "to": "e"},
        ],
        "decisions": [
            {
                "id": "d",
                "question": "是否通过",
                "branches": [{"condition": "是", "next": "a"}, {"condition": "否", "next": "e"}],
            }
        ],
        "coverage": [{"source": "判断后处理", "target": "d"}],
    }
    out = json.loads(diagram.draw_diagram("activity", spec=spec, title="单调用测试"))
    assert out.get("artifact_id"), out


def test_draw_diagram_spec_rejects_missing_branch():
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    spec = {
        "source_id": "draw-spec-bad",
        "goal": "缺分支",
        "source_clauses": ["判断后处理"],
        "nodes": [
            {"id": "s", "kind": "start"},
            {"id": "d", "kind": "decision"},
            {"id": "a", "kind": "action"},
            {"id": "e", "kind": "end"},
        ],
        "edges": [{"from": "s", "to": "d"}, {"from": "d", "to": "a", "label": "是"}],
        "coverage": [{"source": "判断后处理", "target": "d"}],
    }
    out = json.loads(diagram.draw_diagram("activity", spec=spec, title="失败测试"))
    assert "error" in out
    assert "判断表" in out["error"] or "两条" in out["error"]


def test_draw_diagram_merges_data_body_into_spec():
    """同时给 data（完整模型）和 spec（只有校验信息）时，图形体自动从 data 合并。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    data = {
        "system": "系统",
        "actors": ["用户"],
        "usecases": ["查询"],
        "relations": [{"from": "用户", "to": "查询"}],
    }
    spec = {
        "goal": "只有覆盖表的 spec",
        "source_text": "用户查询",
        "coverage": [{"source": "用户查询", "target": "查询"}],
    }
    out = json.loads(diagram.draw_diagram("usecase", data=data, spec=spec, title="合并测试"))
    assert out.get("ok") is True, out.get("error")
    assert any("并入 spec" in w for w in (out.get("warnings") or []))


def test_pert_spec_is_ignored_with_clear_reason():
    """pert 没有 spec 编译器：同时给 data 时应忽略 spec 并提示。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    data = {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 5},
            {"name": "B", "from": "1", "to": "3", "duration": 2},
            {"name": "C", "from": "2", "to": "3", "duration": 2},
        ],
    }
    out = json.loads(diagram.draw_diagram("pert", data=data, spec={"goal": "x"}, title="pert+spec"))
    assert out.get("ok") is True, out.get("error")
    assert any("没有 spec 编译器" in w for w in (out.get("warnings") or []))


def test_pert_spec_without_data_has_clear_error():
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    out = json.loads(diagram.draw_diagram("pert", spec={"goal": "x"}, title="pert 空"))
    assert "没有 spec 编译器" in str(out.get("error"))


def test_source_freeze_happens_only_after_success():
    """第一次编译失败不能冻结 clauses；改对后（哪怕改了措辞）应能通过。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    uid = "freeze-only-on-success"
    base = {
        "source_id": uid,
        "goal": "冻结时机",
        "source_text": "甲 乙",
        "source_clauses": ["甲", "乙"],
        "coverage": [{"clause": "甲", "targets": ["n1"]}, {"clause": "乙", "targets": ["n1"]}],
        "lanes": ["A"],
        "nodes": [
            {"id": "s", "kind": "start", "lane": "A"},
            {"id": "n1", "kind": "action", "label": "做", "lane": "A"},
        ],
        "edges": [{"from": "s", "to": "n1"}],
    }
    bad = json.loads(diagram.draw_diagram("activity", spec=base, title="失败一次"))
    assert bad.get("ok") is not True
    fixed = dict(base)
    fixed["source_clauses"] = ["甲", "乙改"]
    fixed["coverage"] = [{"clause": "甲", "targets": ["n1"]}, {"clause": "乙改", "targets": ["n1"]}]
    fixed["nodes"] = base["nodes"] + [{"id": "e", "kind": "end", "lane": "A"}]
    fixed["edges"] = [{"from": "s", "to": "n1"}, {"from": "n1", "to": "e"}]
    good = json.loads(diagram.draw_diagram("activity", spec=fixed, title="改对后"))
    assert good.get("ok") is True, good.get("error")


def _decision_data(decision_id="d1"):
    return {
        "lanes": ["A"],
        "nodes": [
            {"id": "s", "kind": "start", "lane": "A"},
            {"id": "a1", "kind": "action", "label": "处理", "lane": "A"},
            {"id": decision_id, "kind": "decision", "label": "?", "lane": "A"},
            {"id": "e", "kind": "end", "lane": "A"},
        ],
        "edges": [
            {"from": "s", "to": "a1"},
            {"from": "a1", "to": decision_id},
            {"from": decision_id, "to": "e", "label": "是"},
            {"from": decision_id, "to": "a1", "label": "否"},
        ],
    }


def _plan(decision_id="d1"):
    from deck.tools import diagram_plan

    return json.loads(
        diagram_plan.diagram_plan(
            "activity",
            "判断表测试",
            [
                {
                    "id": decision_id,
                    "question": "是否通过",
                    "branches": [
                        {"condition": "是", "next": "a1"},
                        {"condition": "否", "next": "end"},
                    ],
                }
            ],
        )
    )


def test_draw_diagram_autobinds_recent_matching_plan():
    """先调 diagram_plan、画图时漏传 plan_id：应自动复用同决策 id 的最近判断表。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    _plan("d1")
    out = json.loads(diagram.draw_diagram("activity", data=_decision_data("d1"), title="自动复用"))
    assert out.get("ok") is True, out.get("error")


def test_draw_diagram_accepts_inline_decisions():
    """判断表直接写进 data.decisions：一次调用就能画，不用先调 diagram_plan。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    data = _decision_data("d1")
    data["decisions"] = [
        {
            "id": "d1",
            "question": "是否通过",
            "branches": [
                {"condition": "是", "next": "a1"},
                {"condition": "否", "next": "end"},
            ],
        }
    ]
    out = json.loads(diagram.draw_diagram("activity", data=data, title="内联判断表"))
    assert out.get("ok") is True, out.get("error")


def test_plan_gate_error_hints_when_plan_mismatch():
    """判断表存在但决策节点对不上时，报错里要带最近可用 plan_id。"""
    sandbox.set_owner("draw_spec_test")
    sandbox.set_session("s")
    planned = _plan("d1")
    pid = planned["plan_id"]
    out = json.loads(diagram.draw_diagram("activity", data=_decision_data("d9"), title="对不上"))
    assert "error" in out
    assert pid in out["error"]
