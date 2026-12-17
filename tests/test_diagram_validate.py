from deck.tools import diagram_validate as v


def test_activity_rejects_decision_with_one_exit():
    data = {
        "nodes": [
            {"id": "s", "kind": "start"},
            {"id": "d", "kind": "decision", "label": "行不行"},
            {"id": "e", "kind": "end"},
        ],
        "edges": [{"from": "s", "to": "d"}, {"from": "d", "to": "e", "label": "是"}],
    }
    errors, _ = v.validate_activity(data)
    assert any("判断节点至少要有两条出边" in e for e in errors)


def test_activity_rejects_unreachable_and_dead_end():
    data = {
        "nodes": [
            {"id": "s", "kind": "start"},
            {"id": "a", "kind": "action"},
            {"id": "x", "kind": "action"},
            {"id": "e", "kind": "end"},
        ],
        "edges": [{"from": "s", "to": "a"}, {"from": "a", "to": "e"}],
    }
    errors, _ = v.validate_activity(data)
    assert any("不可达" in e for e in errors)


def test_activity_fork_join_degrees():
    data = {
        "nodes": [
            {"id": "s", "kind": "start"},
            {"id": "f", "kind": "fork"},
            {"id": "a", "kind": "action"},
            {"id": "b", "kind": "action"},
            {"id": "j", "kind": "join"},
            {"id": "e", "kind": "end"},
        ],
        "edges": [
            {"from": "s", "to": "f"},
            {"from": "f", "to": "a"},
            {"from": "f", "to": "b"},
            {"from": "a", "to": "j"},
            {"from": "b", "to": "j"},
            {"from": "j", "to": "e"},
        ],
    }
    errors, _ = v.validate_activity(data)
    assert not errors


def test_usecase_rejects_actor_without_association_and_bad_include():
    data = {
        "actors": ["普通用户", "管理员"],
        "usecases": ["查询", "审核"],
        "relations": [
            {"from": "普通用户", "to": "查询"},
            {"from": "查询", "to": "管理员", "type": "include"},
        ],
    }
    errors, _ = v.validate_usecase(data)
    assert any("关联任何用例" in e for e in errors)
    assert any("include 两端必须都是用例" in e for e in errors)


def test_usecase_valid_model():
    data = {
        "system": "系统",
        "actors": ["普通用户", "管理员"],
        "usecases": ["查询", "审核", "实名"],
        "relations": [
            {"from": "普通用户", "to": "查询"},
            {"from": "管理员", "to": "审核"},
            {"from": "查询", "to": "实名", "type": "include"},
        ],
    }
    errors, _ = v.validate_usecase(data)
    assert not errors


def test_vopc_requires_three_roles():
    data = {"nodes": [{"id": "b", "kind": "boundary"}], "edges": []}
    errors, _ = v.validate_vopc(data)
    assert any("control" in e for e in errors)
    assert any("entity" in e for e in errors)


def test_usecase_generalization_counts_as_relation():
    data = {
        "system": "系统",
        "actors": ["用户"],
        "usecases": [
            {"id": "login", "label": "登录"},
            {"id": "pwd", "label": "账号密码登录"},
            {"id": "sms", "label": "验证码登录"},
        ],
        "relations": [
            {"type": "association", "from": "用户", "to": "login"},
            {"type": "generalization", "from": "pwd", "to": "login"},
            {"type": "generalization", "from": "sms", "to": "login"},
        ],
    }
    errors, _ = v.validate_usecase(data)
    assert not any("没有关联" in e for e in errors), errors


def test_usecase_flags_public_usecase_abuse():
    data = {
        "system": "系统",
        "actors": ["用户", "主管", "管理员"],
        "usecases": ["登录", "提交申请", "审批申请", "查询"],
        "relations": [
            {"type": "association", "from": "用户", "to": "登录"},
            {"type": "association", "from": "主管", "to": "登录"},
            {"type": "association", "from": "管理员", "to": "登录"},
            {"type": "association", "from": "用户", "to": "提交申请"},
            {"type": "association", "from": "主管", "to": "审批申请"},
            {"type": "association", "from": "管理员", "to": "查询"},
            {"type": "include", "from": "提交申请", "to": "登录"},
            {"type": "include", "from": "审批申请", "to": "登录"},
            {"type": "include", "from": "查询", "to": "登录"},
        ],
    }
    errors, warnings = v.validate_usecase(data)
    assert any("既被参与者直接关联" in e or "被 3 个参与者直接关联" in e for e in errors)


def _seq_data():
    return {
        "actors": [
            {"id": "u", "label": "申请人", "kind": "actor", "is_actor": True},
            {"id": "b", "label": "用车申请界面", "kind": "boundary"},
            {"id": "c", "label": "用车申请控制", "kind": "control"},
            {"id": "e", "label": "用车申请", "kind": "entity"},
        ],
        "messages": [
            {"from": "u", "to": "b", "text": "提交用车申请"},
            {"from": "b", "to": "c", "text": "创建申请"},
            {"from": "c", "to": "e", "text": "保存"},
            {"from": "c", "to": "b", "text": "返回结果", "dashed": True},
        ],
        "activations": [{"actor": "b", "from": 0, "to": 3}],
    }


def test_sequence_valid_passes():
    errors, warnings = v.validate_sequence(_seq_data())
    assert errors == []
    assert warnings == []


def test_sequence_rejects_string_actor_and_missing_kind():
    data = _seq_data()
    data["actors"].append("字符串参与者")
    errors, _ = v.validate_sequence(data)
    assert any("必须是对象" in e for e in errors)
    data = _seq_data()
    data["actors"][1].pop("kind")
    errors, _ = v.validate_sequence(data)
    assert any("缺少 kind" in e for e in errors)


def test_sequence_rejects_unknown_message_endpoint():
    data = _seq_data()
    data["messages"].append({"from": "u", "to": "不存在对象", "text": "x"})
    errors, _ = v.validate_sequence(data)
    assert any("不是 actors 里的参与者" in e for e in errors)


def test_sequence_rejects_activation_index_out_of_range():
    data = _seq_data()
    data["activations"].append({"actor": "c", "from": 0, "to": 9})
    errors, _ = v.validate_sequence(data)
    assert any("超出 messages" in e for e in errors)


def test_sequence_warns_empty_message_text():
    data = _seq_data()
    data["messages"].append({"from": "u", "to": "b"})
    errors, warnings = v.validate_sequence(data)
    assert errors == []
    assert any("没有文字" in w for w in warnings)


def test_validate_diagram_dispatches_sequence():
    errors, _ = v.validate_diagram("sequence", _seq_data())
    assert errors == []
    errors, _ = v.validate_diagram("时序图", _seq_data())
    assert errors == []
