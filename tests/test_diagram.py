"""draw_diagram：每种图都能画出来，且不吞内容 / 不炸。"""
import json
import os

from deck.tools import diagram, diagram_plan


def test_树_红黑树():
    out = json.loads(diagram.draw_diagram("tree", {
        "nodes": [
            {"id": "r", "label": "30", "color": "black"},
            {"id": "l", "label": "15", "color": "red"},
            {"id": "rr", "label": "45", "color": "black"},
        ],
        "edges": [["r", "l"], ["r", "rr"]],
    }, "红黑树"))
    assert out["ok"] and len(out["artifact_id"]) == 16


def test_流程图带判断():
    plan = json.loads(diagram_plan.diagram_plan("flow", "判断流程", [
        {"id": "d", "question": "x > 0 ?", "branches": [
            {"condition": "是", "next": "y"},
            {"condition": "否", "next": "n"},
        ]},
    ]))
    out = json.loads(diagram.draw_diagram("flow", {
        "nodes": [
            {"id": "s", "label": "开始", "kind": "start"},
            {"id": "d", "label": "x > 0 ?", "kind": "decision"},
            {"id": "y", "label": "输出正数"},
            {"id": "n", "label": "输出非正数"},
            {"id": "e", "label": "结束", "kind": "end"},
        ],
        "edges": [{"from": "s", "to": "d"},
                  {"from": "d", "to": "y", "label": "是"},
                  {"from": "d", "to": "n", "label": "否"},
                  {"from": "y", "to": "e"}, {"from": "n", "to": "e"}],
    }, "判断流程", plan_id=plan["plan_id"]))
    assert out["ok"]


def test_数据流图():
    out = json.loads(diagram.draw_diagram("dataflow", {
        "nodes": [
            {"id": "u", "label": "用户", "kind": "entity"},
            {"id": "p", "label": "登录校验", "kind": "process"},
            {"id": "db", "label": "用户表", "kind": "store"},
        ],
        "edges": [["u", "p", "账号密码"], ["p", "db", "查询"]],
    }, "登录数据流"))
    assert out["ok"]


def test_架构图():
    out = json.loads(diagram.draw_diagram("arch", {
        "layers": [
            {"name": "接入层", "items": ["Nginx", "CDN"]},
            {"name": "服务层", "items": ["FastAPI", "Worker"]},
            {"name": "存储层", "items": ["SQLite", "Redis"]},
        ],
    }, "系统架构"))
    assert out["ok"]


def test_时序图():
    out = json.loads(diagram.draw_diagram("sequence", {
        "actors": [{"label": "客户端", "kind": "actor"}, {"label": "服务端", "kind": "actor"}],
        "messages": [{"from": "客户端", "to": "服务端", "text": "POST /api/chat"},
                     {"from": "服务端", "to": "客户端", "text": "SSE 流式返回", "dashed": True}],
    }, "聊天时序"))
    assert out["ok"]


def test_图表三种():
    for kind in ("bar", "line", "pie"):
        out = json.loads(diagram.draw_diagram("chart", {
            "kind": kind,
            "labels": ["O(n)", "O(log n)", "O(1)"],
            "values": [100, 7, 1],
        }, f"{kind} 对比"))
        assert out["ok"], kind


def test_时间线():
    out = json.loads(diagram.draw_diagram("timeline", {
        "items": [{"time": "2024", "text": "立项"}, {"time": "2025", "text": "上线"}],
    }, "项目时间线"))
    assert out["ok"]


def test_不认识类型给提示():
    out = json.loads(diagram.draw_diagram("spaceship", {"nodes": []}))
    assert "error" in out and "render_html" in out["error"]


def test_空数据报错():
    out = json.loads(diagram.draw_diagram("tree", {"nodes": []}))
    assert "error" in out


def test_标签转义不注入():
    out = json.loads(diagram.draw_diagram("flow", {
        "nodes": [{"id": "a", "label": "<script>alert(1)</script>"}],
    }))
    assert out["ok"]
    html = diagram.render.get_artifact(out["artifact_id"])["html"]
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_ER图():
    out = json.loads(diagram.draw_diagram("er", {
        "entities": [
            {"name": "用户", "attributes": [{"name": "id", "pk": True}, {"name": "昵称"}]},
            {"name": "订单", "attributes": [{"name": "id", "pk": True},
                                            {"name": "用户id", "fk": True},
                                            {"name": "金额"}]},
        ],
        "relations": [{"from": "用户", "to": "订单", "label": "下单",
                       "cardinality": "1:N"}],
    }, "电商 ER 图"))
    assert out["ok"]
    html = diagram.render.get_artifact(out["artifact_id"])["html"]
    assert "用户" in html and "订单" in html and "下单" in html


def _rects(svg):
    """取出画布里所有节点矩形（跳过 fill=none 的整张画布背景）。"""
    import re
    out = []
    for m in re.finditer(
            r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([-\d.]+)" height="([-\d.]+)" '
            r'[^>]*?fill="([^"]+)"', svg):
        x, y, w, h, fill = m.groups()
        if fill == "none":
            continue
        out.append((float(x), float(y), float(w), float(h)))
    return out


def test_数据流图节点不重叠():
    """回归：以前固定三列坐标 + 写死连线偏移，节点/标签会压在一起。"""
    out = json.loads(diagram.draw_diagram("dataflow", {
        "nodes": [
            {"id": "s1", "label": "读者", "kind": "entity"},
            {"id": "s2", "label": "图书馆管理员", "kind": "entity"},
            {"id": "p1", "label": "1 查询图书信息", "kind": "process"},
            {"id": "p2", "label": "2 办理借书登记", "kind": "process"},
            {"id": "d1", "label": "D1 图书信息库", "kind": "store"},
            {"id": "d2", "label": "D2 借阅记录库", "kind": "store"},
        ],
        "edges": [["s1", "p1", "查询请求"], ["p1", "d1", "结果"],
                  ["s2", "p2", "借阅请求"], ["p2", "d2", "记录"]],
    }, "0 层数据流图"))
    svg = diagram.render.get_artifact(out["artifact_id"])["html"]
    rects = [r for r in _rects(svg) if r[2] > 20 and r[3] > 20]
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            x1, y1, w1, h1 = rects[i]
            x2, y2, w2, h2 = rects[j]
            overlap_x = min(x1 + w1, x2 + w2) - max(x1, x2)
            overlap_y = min(y1 + h1, y2 + h2) - max(y1, y2)
            assert overlap_x <= 1 or overlap_y <= 1, f"节点重叠: {rects[i]} / {rects[j]}"


def test_ER图节点不重叠():
    out = json.loads(diagram.draw_diagram("er", {
        "entities": [
            {"name": "用户", "attributes": [{"name": "id", "pk": True},
                                            {"name": "昵称"}, {"name": "手机号"}]},
            {"name": "订单", "attributes": [{"name": "id", "pk": True},
                                            {"name": "用户id", "fk": True}]},
            {"name": "商品", "attributes": [{"name": "id", "pk": True},
                                            {"name": "名称"}, {"name": "价格"}]},
            {"name": "订单明细", "attributes": [{"name": "订单id", "pk": True},
                                                {"name": "商品id", "fk": True}]},
        ],
        "relations": [
            {"from": "用户", "to": "订单", "label": "下单", "cardinality": "1:N"},
            {"from": "订单", "to": "订单明细", "label": "包含", "cardinality": "1:N"},
            {"from": "商品", "to": "订单明细", "label": "属于", "cardinality": "1:N"},
        ],
    }, "电商 ER 图"))
    svg = diagram.render.get_artifact(out["artifact_id"])["html"]
    # 只看实体主体框（标题栏是叠在主体上的，高度 30，这里排除掉）
    rects = [r for r in _rects(svg) if r[2] > 20 and r[3] > 45]
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            x1, y1, w1, h1 = rects[i]
            x2, y2, w2, h2 = rects[j]
            overlap_x = min(x1 + w1, x2 + w2) - max(x1, x2)
            overlap_y = min(y1 + h1, y2 + h2) - max(y1, y2)
            assert overlap_x <= 1 or overlap_y <= 1, f"实体框重叠: {rects[i]} / {rects[j]}"


def test_状态转换图_符号():
    """状态图：初始实心点、终态同心圆、三段式状态框。"""
    data = {
        "initial": "空闲",
        "finals": ["断线"],
        "states": [
            {"name": "空闲"},
            {"name": "拨号音", "variables": "timer=0", "activities": "do/响蜂鸣音"},
            {"name": "断线"},
        ],
        "transitions": [
            {"from": "空闲", "to": "拨号音", "event": "拿起听筒"},
            {"from": "拨号音", "to": "断线", "event": "挂断"},
        ],
    }
    out = json.loads(diagram.draw_diagram("state", data, "测试状态图"))
    assert out.get("artifact_id"), out
    html = diagram.svg_of(out["artifact_id"]) or ""
    if html:
        assert "doublecircle" in html or "ellipse" in html


def test_PERT网络图():
    """PERT/双代号网络图：圆圈节点 + 箭线活动，按活动表画。"""
    data = {
        "activities": [
            {"name": "A", "from": 1, "to": 2, "duration": 2},
            {"name": "B", "from": 1, "to": 3, "duration": 3},
            {"name": "C", "from": 1, "to": 4, "duration": 3},
            {"name": "D", "from": 2, "to": 5, "duration": 3},
            {"name": "E", "from": 2, "to": 9, "duration": 3},
            {"name": "F", "from": 3, "to": 5, "duration": 1},
            {"name": "G", "from": 3, "to": 6, "duration": 2},
            {"name": "H", "from": 3, "to": 7, "duration": 3},
            {"name": "I", "from": 4, "to": 7, "duration": 5},
            {"name": "J", "from": 4, "to": 8, "duration": 3},
            {"name": "K", "from": 5, "to": 6, "duration": 3},
            {"name": "L", "from": 6, "to": 9, "duration": 4},
            {"name": "M", "from": 7, "to": 9, "duration": 4},
            {"name": "N", "from": 8, "to": 9, "duration": 3},
            {"name": "O", "from": 9, "to": 10, "duration": 2},
        ],
        "critical_path": ["A", "D", "K", "L", "O"],
    }
    out = json.loads(diagram.draw_diagram("pert", data, "PERT 网络图测试"))
    assert out.get("artifact_id"), out
    html = diagram.render.get_artifact(out["artifact_id"])["html"]
    assert "<svg" in html
    assert "circle" in html or "ellipse" in html
    assert "A" in html and "10" in html


def test_网络图别名():
    out = json.loads(diagram.draw_diagram("网络图", {
        "activities": [{"name": "A", "from": 1, "to": 2, "duration": 2}],
    }, "别名测试"))
    assert out.get("artifact_id"), out


def test_PERT时间参数标注():
    """箭线按黑板/教材格式：活动名(总时差) 一行，持续时间 (ES, LS) 一行。"""
    data = {"activities": [
        {"name": "A", "from": 1, "to": 3, "duration": 2},
        {"name": "B", "from": 1, "to": 2, "duration": 4},
        {"name": "C", "from": 3, "to": 4, "duration": 1},
        {"name": "D", "from": 2, "to": 4, "duration": 3},
    ]}
    dot = diagram._dot_pert(data)
    assert "A(4)\\n2 (0, 4)" in dot
    assert "B(0)\\n4 (0, 0)" in dot
    assert "C(4)\\n1 (2, 6)" in dot
    assert "D(0)\\n3 (4, 4)" in dot


def test_画图可以保存到工作区():
    """save_path 必须真的落盘，且是有效的 PNG。"""
    path = "pytest-artifacts/pert-save.png"
    out = json.loads(diagram.draw_diagram(
        "pert",
        {"activities": [{"name": "A", "from": 1, "to": 2, "duration": 2}]},
        "保存测试", save_path=path))
    assert out.get("saved_path"), out
    assert out.get("saved_format") == "png", out
    from deck import sandbox
    full = os.path.join(sandbox.user_workspace(), path)
    assert os.path.exists(full) and os.path.getsize(full) > 1000
    with open(full, "rb") as fh:
        assert fh.read(8) == b"\x89PNG\r\n\x1a\n"
    os.remove(full)


def test_render_html可以保存到工作区():
    from deck import sandbox
    from deck.tools import render
    out = json.loads(render.render_html(
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40">'
        '<rect width="120" height="40" fill="#fff" stroke="#333"/>'
        '<text x="20" y="25">测试</text></svg>',
        "保存HTML测试", save_path="pytest-artifacts/card.svg"))
    assert out.get("saved_path"), out
    full = os.path.join(sandbox.user_workspace(), "pytest-artifacts/card.svg")
    assert os.path.exists(full) and os.path.getsize(full) > 50
    os.remove(full)


def test_活动图支持任意泳道数量():
    """activity 的 lanes 是动态数组，不是固定三条。"""
    for lanes in (["申请人", "管理员"], ["A", "B", "C", "D"]):
        data = {
            "lanes": lanes,
            "nodes": [
                {"id": "s", "lane": lanes[0], "kind": "start", "row": 0},
                {"id": "a", "lane": lanes[0], "kind": "action", "label": "提交", "row": 1},
                {"id": "d", "lane": lanes[1], "kind": "decision", "label": "是否通过", "row": 2},
                {"id": "e", "lane": lanes[-1], "kind": "end", "row": 3},
                {"id": "e2", "lane": lanes[-1], "kind": "end", "row": 3},
            ],
            "edges": [{"from": "s", "to": "a"}, {"from": "a", "to": "d"},
                      {"from": "d", "to": "e", "label": "是"},
                      {"from": "d", "to": "e2", "label": "否"}],
        }
        plan = json.loads(diagram_plan.diagram_plan("activity", "泳道数测试", [
            {"id": "d", "question": "是否通过", "branches": [
                {"condition": "是", "next": "e"},
                {"condition": "否", "next": "e2"},
            ]},
        ]))
        out = json.loads(diagram.draw_diagram("activity", data, "泳道数测试", plan_id=plan["plan_id"]))
        assert out.get("artifact_id"), out
        svg = diagram.svg_of(out["artifact_id"]) or ""
        for lane in lanes:
            assert lane in svg


def test_用例图画小人和系统边界():
    data = {
        "system": "预约挂号系统",
        "actors": ["普通用户", "系统管理员"],
        "usecases": ["查询门诊", "审核注册信息", "预约挂号"],
        "relations": [
            {"from": "普通用户", "to": "查询门诊"},
            {"from": "系统管理员", "to": "审核注册信息"},
            {"from": "普通用户", "to": "预约挂号", "type": "association"},
            {"from": "预约挂号", "to": "查询门诊", "type": "include"},
        ],
    }
    out = json.loads(diagram.draw_diagram("usecase", data, "用例图测试"))
    svg = diagram.svg_of(out["artifact_id"]) or ""
    assert "预约挂号系统" in svg
    assert "普通用户" in svg
    assert "«include»" in svg


def test_最终产物deliverable参数():
    data = {
        "lanes": ["申请人", "管理员"],
        "nodes": [
            {"id": "s", "lane": "申请人", "kind": "start"},
            {"id": "a", "lane": "申请人", "kind": "action", "label": "提交"},
            {"id": "e", "lane": "管理员", "kind": "end"},
        ],
        "edges": [{"from": "s", "to": "a"}, {"from": "a", "to": "e"}],
    }
    out = json.loads(diagram.draw_diagram("activity", data, "交付标记", deliverable=True))
    assert out.get("artifact_id"), out
    assert out.get("deliverable") is True
