"""PERT 任务表 → 最简双代号网络（能合并节点就不用虚活动）。"""

from deck.tools import diagram
from deck.tools.diagram_validate import validate_pert


def _a5():
    return [
        {"task": "A", "preds": [], "duration": 2},
        {"task": "B", "preds": [], "duration": 3},
        {"task": "C", "preds": ["A"], "duration": 3},
        {"task": "D", "preds": ["A"], "duration": 3},
        {"task": "E", "preds": ["B"], "duration": 1},
        {"task": "F", "preds": ["B"], "duration": 2},
        {"task": "G", "preds": ["D", "E"], "duration": 3},
        {"task": "H", "preds": ["F"], "duration": 3},
        {"task": "I", "preds": ["G", "H"], "duration": 4},
        {"task": "J", "preds": ["C", "I"], "duration": 3},
    ]


def test_a5_table_gets_dummy_free_network():
    auto = diagram._pert_auto_aoa(_a5())
    assert auto is not None
    acts = auto["activities"]
    assert len(acts) == 10
    assert all(a["duration"] > 0 for a in acts)  # 没有虚活动
    assert len(auto["nodes"]) == 8
    data = {"nodes": auto["nodes"], "activities": acts, "dependencies": _a5()}
    errors, _ = validate_pert(data)
    assert errors == [], errors


def test_table_that_needs_dummy_returns_none():
    # X、Y 同起点；W 依赖 X、Y，Z 只依赖 X —— 必须用虚活动，自动排版应放弃
    deps = [
        {"task": "X", "preds": [], "duration": 2},
        {"task": "Y", "preds": [], "duration": 3},
        {"task": "Z", "preds": ["X"], "duration": 1},
        {"task": "W", "preds": ["X", "Y"], "duration": 1},
    ]
    assert diagram._pert_auto_aoa(deps) is None
