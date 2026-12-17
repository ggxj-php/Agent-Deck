"""PERT 箭线标签：活动名(总时差) 一行，工期 (ES, LS) 一行。"""

from deck.tools import diagram


def _net():
    return {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 2},
            {"name": "B", "from": "1", "to": "3", "duration": 3},
            {"name": "C", "from": "2", "to": "3", "duration": 1},
        ],
    }


def test_pert_label_moves_tf_after_activity_name():
    svg = diagram.draw_pert(_net())
    assert "A(0)" in svg
    assert "2 (0, 0)" in svg
    # 旧格式把总时差放在 (ES, LS) 后面，新格式不应再出现
    assert "2 (0, 0) 0" not in svg


def test_dummy_activity_shows_as_xuhuodong():
    data = {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 2},
            {"name": "B", "from": "1", "to": "3", "duration": 3},
            {"name": "d1", "from": "2", "to": "3", "duration": 0},
        ],
    }
    svg = diagram.draw_pert(data)
    assert "虚活动(" in svg
    assert "d1(" not in svg


def test_dummy_edge_is_dashed():
    data = {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 2},
            {"name": "B", "from": "1", "to": "3", "duration": 3},
            {"name": "d1", "from": "2", "to": "3", "duration": 0},
        ],
    }
    dot = diagram._dot_pert(data)
    assert dot.count("dashed") == 1
    assert "虚活动" in dot
