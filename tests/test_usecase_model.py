import json

import pytest

from deck.tools import usecase_model

pytestmark = pytest.mark.usefixtures("local_diagram_mode")


def _base(source_id="test-usecase"):
    return {
        "source_id": source_id,
        "goal": "公司用车管理系统用例模型",
        "source_clauses": [
            "员工填写申请并提交",
            "员工打印用车单",
            "部门经理在线审批",
            "车辆管理员办理手续",
            "审批时查询车辆信息",
            "打印出库单",
            "记录车辆出库信息",
        ],
        "actors": [
            {"id": "employee", "label": "员工"},
            {"id": "manager", "label": "部门经理"},
            {"id": "vehicle_admin", "label": "车辆管理员"},
        ],
        "use_cases": [
            {"id": "apply", "label": "提交用车申请"},
            {"id": "print_form", "label": "打印用车单"},
            {"id": "approve", "label": "审批用车申请"},
            {"id": "handover", "label": "办理用车手续"},
            {"id": "query_vehicle", "label": "查询车辆信息"},
            {"id": "print_out", "label": "打印出库单"},
            {"id": "record_out", "label": "记录车辆出库信息"},
        ],
        "relations": [
            {"type": "association", "from": "employee", "to": "apply"},
            {"type": "association", "from": "employee", "to": "print_form"},
            {"type": "association", "from": "manager", "to": "approve"},
            {"type": "association", "from": "vehicle_admin", "to": "handover"},
            {"type": "include", "from": "approve", "to": "query_vehicle"},
            {"type": "include", "from": "handover", "to": "query_vehicle"},
            {"type": "include", "from": "handover", "to": "print_out"},
            {"type": "include", "from": "handover", "to": "record_out"},
        ],
        "coverage": [
            {"source": "员工填写申请并提交", "target": "apply"},
            {"source": "员工打印用车单", "target": "print_form"},
            {"source": "部门经理在线审批", "target": "approve"},
            {"source": "车辆管理员办理手续", "target": "handover"},
            {"source": "审批时查询车辆信息", "target": "query_vehicle"},
            {"source": "打印出库单", "target": "print_out"},
            {"source": "记录车辆出库信息", "target": "record_out"},
        ],
    }


def test_correct_model_compiles():
    out = json.loads(usecase_model.usecase_model(_base()))
    assert out["ok"] is True
    assert out["summary"]["actors"] == 3
    assert out["summary"]["usecases"] == 7
    assert out["summary"]["errors"] == 0


def test_missing_source_coverage_is_error():
    s = _base("test-missing")
    s["source_clauses"] += ["补充要求：还车登记"]
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is False
    assert any("还车登记" in d["message"] for d in out["diagnostics"])


def test_bad_include_endpoint_is_error():
    s = _base("test-bad-include")
    s["relations"].append({"type": "include", "from": "handover", "to": "missing"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is False


def test_duplicate_similar_usecase_is_warning():
    s = _base("test-dup")
    s["use_cases"].append({"id": "view_vehicle", "label": "查看车辆信息"})
    s["relations"].append({"type": "include", "from": "approve", "to": "view_vehicle"})
    out = json.loads(usecase_model.usecase_model(s))
    assert any(d["code"] in ("UC022", "UC023") for d in out["diagnostics"])


def test_actor_generalization_allowed():
    s = _base("test-generalization")
    s["actors"] += [{"id": "normal", "label": "普通用户"}]
    s["relations"].append({"type": "generalization", "from": "normal", "to": "employee"})
    s["relations"].append({"type": "association", "from": "normal", "to": "print_form"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is True, out


def test_auto_source_scope_by_goal():
    a = _base("auto-a")
    a.pop("source_id", None)
    a["goal"] = "Q4 Blog 用例模型"
    a["source_clauses"] = ["Q4 第一条", "Q4 第二条"]
    a["coverage"] = [
        {"clause": "Q4 第一条", "targets": ["apply"]},
        {"clause": "Q4 第二条", "targets": ["print_form"]},
    ]
    out1 = json.loads(usecase_model.usecase_model(a))
    assert out1.get("ok") is True, out1
    b = _base("auto-b")
    b.pop("source_id", None)
    b["goal"] = "另一道完全不同的用例题"
    b["source_clauses"] = ["另一题第一句", "另一题第二句"]
    b["coverage"] = [
        {"clause": "另一题第一句", "targets": ["apply"]},
        {"clause": "另一题第二句", "targets": ["print_form"]},
    ]
    out2 = json.loads(usecase_model.usecase_model(b))
    assert out2.get("ok") is True, out2


def test_actor_child_inherits_parent_association():
    s = _base("test-inherit")
    s["actors"].append({"id": "normal", "label": "普通用户"})
    s["relations"].append({"type": "generalization", "from": "normal", "to": "employee"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is True, out


def test_generalization_mixed_type_rejected():
    s = _base("test-mixed-gen")
    s["relations"].append({"type": "generalization", "from": "employee", "to": "apply"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is False


def test_include_extend_actor_endpoint_rejected():
    s = _base("test-rel-actor")
    s["relations"].append({"type": "include", "from": "employee", "to": "apply"})
    s["relations"].append({"type": "extend", "from": "apply", "to": "employee"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is False


def test_usecase_generalization_allowed():
    s = _base("test-uc-gen")
    s["use_cases"].append({"id": "special_apply", "label": "加急用车申请"})
    s["relations"].append({"type": "generalization", "from": "special_apply", "to": "apply"})
    s["relations"].append({"type": "association", "from": "employee", "to": "special_apply"})
    out = json.loads(usecase_model.usecase_model(s))
    assert out["ok"] is True, out


def test_generalization_between_usecases_is_not_isolated():
    spec = {
        "source_id": "test-uc-generalization",
        "goal": "登录方式泛化",
        "source_clauses": ["用户登录", "账号密码登录", "验证码登录"],
        "actors": ["用户"],
        "use_cases": [
            {"id": "login", "label": "登录"},
            {"id": "pwd_login", "label": "账号密码登录"},
            {"id": "sms_login", "label": "验证码登录"},
        ],
        "relations": [
            {"type": "association", "from": "用户", "to": "login"},
            {"type": "generalization", "from": "pwd_login", "to": "login"},
            {"type": "generalization", "from": "sms_login", "to": "login"},
        ],
        "coverage": [
            {"source": "用户登录", "target": "login"},
            {"source": "账号密码登录", "target": "pwd_login"},
            {"source": "验证码登录", "target": "sms_login"},
        ],
    }
    out = json.loads(usecase_model.usecase_model(spec))
    assert out["ok"] is True, out["diagnostics"]
    assert out["c_check"]["ok"] is True


def test_c_check_text_is_readable():
    text = usecase_model._c_check_text({"stderr": "CUSE 账号密码登录\nCUSE 验证码登录\n"})
    assert "账号密码登录" in text and "验证码登录" in text
    assert "没有任何关系" in text
    assert "CUSE" not in text


def test_public_usecase_include_abuse_is_error():
    spec = {
        "source_id": "test-uc-login-abuse",
        "goal": "登录被大量 include 的模型",
        "source_clauses": ["用户登录", "提交用车申请", "审批用车申请", "查询车辆"],
        "actors": ["用户", "主管", "管理员"],
        "use_cases": ["登录", "提交用车申请", "审批用车申请", "查询车辆"],
        "relations": [
            {"type": "association", "from": "用户", "to": "登录"},
            {"type": "association", "from": "主管", "to": "登录"},
            {"type": "association", "from": "管理员", "to": "登录"},
            {"type": "association", "from": "用户", "to": "提交用车申请"},
            {"type": "association", "from": "主管", "to": "审批用车申请"},
            {"type": "association", "from": "管理员", "to": "查询车辆"},
            {"type": "include", "from": "提交用车申请", "to": "登录"},
            {"type": "include", "from": "审批用车申请", "to": "登录"},
            {"type": "include", "from": "查询车辆", "to": "登录"},
        ],
        "coverage": [
            {"source": "用户登录", "target": "登录"},
            {"source": "提交用车申请", "target": "提交用车申请"},
            {"source": "审批用车申请", "target": "审批用车申请"},
            {"source": "查询车辆", "target": "查询车辆"},
        ],
    }
    out = json.loads(usecase_model.usecase_model(spec))
    assert out["ok"] is False
    assert any(d["code"] == "UC026" for d in out["diagnostics"])
