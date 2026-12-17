from deck.tools import diagram_validate as v


def _net():
    return {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 5},
            {"name": "B", "from": "1", "to": "3", "duration": 2},
            {"name": "C", "from": "2", "to": "3", "duration": 2},
        ],
    }


def test_valid_aoa_passes():
    errors, warnings = v.validate_pert(_net())
    assert errors == []
    assert any("dependencies" in w for w in warnings)  # 提示补任务表做语义校验


def test_duplicate_node_pair_is_error():
    data = _net()
    data["activities"].append({"name": "D", "from": "1", "to": "2", "duration": 1})
    errors, _ = v.validate_pert(data)
    assert any("同一对节点之间只能有一条活动" in e for e in errors)


def test_cycle_and_no_source_is_error():
    data = {
        "nodes": ["1", "2"],
        "activities": [
            {"name": "A", "from": "1", "to": "2", "duration": 1},
            {"name": "B", "from": "2", "to": "1", "duration": 1},
        ],
    }
    errors, _ = v.validate_pert(data)
    assert any("源点" in e or "环" in e for e in errors)


def test_multiple_sources_is_error():
    data = {
        "nodes": ["1", "2", "3"],
        "activities": [
            {"name": "A", "from": "1", "to": "3", "duration": 1},
            {"name": "B", "from": "2", "to": "3", "duration": 1},
        ],
    }
    errors, _ = v.validate_pert(data)
    assert any("唯一源点" in e for e in errors)


def test_dependencies_must_match_aoa():
    data = _net()
    data["dependencies"] = [
        {"task": "A", "preds": [], "duration": 5},
        {"task": "B", "preds": [], "duration": 2},
        {"task": "C", "preds": ["B"], "duration": 2},  # AOA 里 C 是 A 的后继
    ]
    errors, _ = v.validate_pert(data)
    assert any("依赖不一致" in e for e in errors)


def test_dependencies_match_passes():
    data = _net()
    data["dependencies"] = [
        {"task": "A", "preds": [], "duration": 5},
        {"task": "B", "preds": [], "duration": 2},
        {"task": "C", "preds": ["A"], "duration": 2},
    ]
    errors, _ = v.validate_pert(data)
    assert errors == []


def test_critical_path_must_be_critical_and_sum_to_total():
    data = _net()
    data["critical_path"] = ["A", "C"]
    errors, _ = v.validate_pert(data)
    assert errors == []
    data["critical_path"] = ["A", "B"]  # 和也是 7，但 B 不是关键活动
    errors2, _ = v.validate_pert(data)
    assert any("不是关键活动" in e for e in errors2)
    data["critical_path"] = ["A"]  # 关键活动子集允许（图上只标一部分）
    errors3, _ = v.validate_pert(data)
    assert errors3 == []


def test_validate_diagram_dispatches_pert():
    errors, _ = v.validate_diagram("pert", _net())
    assert errors == []


def _dummy_session_data():
    """真实会话里出错的图：C 通过虚活动 d1 传给 H。"""
    return {
        "nodes": list(range(1, 10)),
        "activities": [
            {"name": "A", "from": 1, "to": 2, "duration": 2},
            {"name": "B", "from": 1, "to": 3, "duration": 3},
            {"name": "C", "from": 1, "to": 4, "duration": 3},
            {"name": "D", "from": 2, "to": 5, "duration": 3},
            {"name": "E", "from": 3, "to": 5, "duration": 1},
            {"name": "F", "from": 3, "to": 6, "duration": 2},
            {"name": "d1", "from": 4, "to": 6, "duration": 0},
            {"name": "G", "from": 5, "to": 7, "duration": 3},
            {"name": "H", "from": 6, "to": 8, "duration": 3},
            {"name": "I", "from": 7, "to": 8, "duration": 4},
            {"name": "J", "from": 8, "to": 9, "duration": 3},
        ],
        "dependencies": [
            {"task": "A", "preds": [], "duration": 2},
            {"task": "B", "preds": [], "duration": 3},
            {"task": "C", "preds": [], "duration": 3},
            {"task": "D", "preds": ["A"], "duration": 3},
            {"task": "E", "preds": ["B"], "duration": 1},
            {"task": "F", "preds": ["B"], "duration": 2},
            {"task": "G", "preds": ["D", "E"], "duration": 3},
            {"task": "H", "preds": ["F", "C"], "duration": 3},
            {"task": "I", "preds": ["G"], "duration": 4},
            {"task": "J", "preds": ["H", "I"], "duration": 3},
        ],
        "critical_path": ["A", "D", "G", "I", "J"],
    }


def test_dummy_activity_is_transparent_for_dependencies():
    """虚活动只传递依赖：H 的紧前应是 F、C，而不是 F、d1。"""
    errors, _ = v.validate_pert(_dummy_session_data())
    assert errors == [], errors


def test_dummy_listed_in_dependencies_is_ignored():
    data = _dummy_session_data()
    data["dependencies"].append({"task": "d1", "preds": ["C"], "duration": 0})
    errors, _ = v.validate_pert(data)
    assert errors == [], errors


def test_network_that_requires_dummy_passes():
    """X、Y 同起点：W 依赖 X、Y，Z 只依赖 X —— 必须用虚活动才能表达。"""
    data = {
        "nodes": [1, 2, 3, 4],
        "activities": [
            {"name": "X", "from": 1, "to": 2, "duration": 2},
            {"name": "Y", "from": 1, "to": 3, "duration": 3},
            {"name": "", "from": 2, "to": 3, "duration": 0},
            {"name": "Z", "from": 2, "to": 4, "duration": 1},
            {"name": "W", "from": 3, "to": 4, "duration": 1},
        ],
        "dependencies": [
            {"task": "X", "preds": [], "duration": 2},
            {"task": "Y", "preds": [], "duration": 3},
            {"task": "Z", "preds": ["X"], "duration": 1},
            {"task": "W", "preds": ["X", "Y"], "duration": 1},
        ],
    }
    errors, _ = v.validate_pert(data)
    assert errors == [], errors


def test_real_dependency_mismatch_still_caught():
    data = _dummy_session_data()
    for row in data["dependencies"]:
        if row["task"] == "H":
            row["preds"] = ["F"]  # 少了 C，应报错
    errors, _ = v.validate_pert(data)
    assert any("依赖不一致" in e for e in errors)
