"""draw_diagram 的语义校验。

规则来源（不发明语义）：
- UML 2.5 Activity Diagrams：Initial/Final/Decision/Merge/Fork/Join 的度数约束
  https://www.omg.org/spec/UML/2.5.1/
- Eclipse UML2 / Papyrus 的模型约束思路：端点必须存在、类型必须匹配、
  关系不能悬空；这里缩成适合本工具 JSON 的子集。
- PlantUML / Mermaid 只做语法校验，本模块补它们不做的图语义。

返回 (errors, warnings)。errors 会让 draw_diagram 直接返回错误，要求模型修数据后重画；
warnings 只提示，不阻断。
"""


def _text(v):
    return str(v or "").strip()


def _norm_kind(value, default="action"):
    k = _text(value).lower()
    return {
        "开始": "start",
        "初始": "start",
        "start": "start",
        "结束": "end",
        "终止": "end",
        "end": "end",
        "判断": "decision",
        "条件": "decision",
        "decision": "decision",
        "分叉": "fork",
        "fork": "fork",
        "汇合": "join",
        "join": "join",
        "动作": "action",
        "活动": "action",
        "action": "action",
    }.get(k, default)


def _graph(nodes, edges):
    ids = []
    seen = set()
    for i, n in enumerate(nodes or []):
        if not isinstance(n, dict):
            continue
        nid = _text(n.get("id") or n.get("name") or f"n{i + 1}")
        if nid in seen:
            continue
        seen.add(nid)
        ids.append(nid)
    es = []
    for i, e in enumerate(edges or []):
        if not isinstance(e, dict):
            continue
        a, b = e.get("from"), e.get("to")
        if a is None or b is None:
            es.append((None, None, e))
        else:
            es.append((_text(a), _text(b), e))
    return ids, set(ids), es


def _reachable(starts, adj):
    seen = set()
    stack = list(starts)
    while stack:
        u = stack.pop()
        if u in seen:
            continue
        seen.add(u)
        stack.extend(adj.get(u, []))
    return seen


def _cycle(nodes, edges):
    adj = {n: [] for n in nodes}
    indeg = {n: 0 for n in nodes}
    for a, b in edges:
        if a in adj and b in adj:
            adj[a].append(b)
            indeg[b] += 1
    q = [n for n in nodes if indeg[n] == 0]
    seen = 0
    while q:
        u = q.pop()
        seen += 1
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    return seen != len(nodes)


def validate_activity(data):
    errors, warnings = [], []
    nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict)]
    edges = data.get("edges") or []
    if not nodes:
        return ["activity 缺少 nodes"], warnings
    ids, idset, es = _graph(nodes, edges)
    raw_ids = [_text(n.get("id") or n.get("name") or f"n{i + 1}") for i, n in enumerate(nodes)]
    if len(raw_ids) != len(set(raw_ids)):
        errors.append("节点 id 重复")
    for a, b, raw in es:
        if a is None or b is None:
            errors.append("存在缺少 from/to 的连线")
        elif a not in idset or b not in idset:
            errors.append(f"连线端点不存在：{a} → {b}")
        elif a == b:
            errors.append(f"节点不能连到自己：{a}")
    valid = [(a, b) for a, b, _ in es if a in idset and b in idset and a != b]
    adj = {n: [] for n in ids}
    radj = {n: [] for n in ids}
    outdeg = {n: 0 for n in ids}
    indeg = {n: 0 for n in ids}
    for a, b in valid:
        adj[a].append(b)
        radj[b].append(a)
        outdeg[a] += 1
        indeg[b] += 1
    kinds = {_text(n.get("id") or n.get("name")): _norm_kind(n.get("kind")) for n in nodes}
    starts = [n for n in ids if kinds[n] == "start"]
    ends = [n for n in ids if kinds[n] == "end"]
    if not starts:
        errors.append("活动图必须有 start 开始节点")
    if not ends:
        errors.append("活动图必须有 end 结束节点")
    if starts and len(starts) > 1:
        warnings.append(f"有 {len(starts)} 个开始节点，确认是否是多区域活动图")
    if ends and len(ends) > 1:
        warnings.append(f"有 {len(ends)} 个结束节点，确认是否都必要")
    for n in starts:
        if indeg[n]:
            errors.append(f"开始节点不能有入边：{n}")
    for n in ends:
        if outdeg[n]:
            errors.append(f"结束节点不能有出边：{n}")
    for n in ids:
        k = kinds[n]
        if k == "decision" and outdeg[n] < 2:
            errors.append(f"判断节点至少要有两条出边：{n}")
        if k == "fork" and outdeg[n] < 2:
            errors.append(f"fork 至少要有两条出边：{n}")
        if k == "join" and indeg[n] < 2:
            errors.append(f"join 至少要有两条入边：{n}")
    forks = [n for n in ids if kinds[n] == "fork"]
    joins = [n for n in ids if kinds[n] == "join"]
    if bool(forks) != bool(joins):
        errors.append("fork 和 join 必须成对出现")
    elif forks and len(forks) != len(joins):
        errors.append(f"fork/join 数量不匹配（{len(forks)} 对 {len(joins)}）")
    if starts:
        reach = _reachable(starts, adj)
        missing = [n for n in ids if n not in reach]
        if missing:
            errors.append("存在从开始节点不可达的节点：" + "、".join(missing[:8]))
    if ends:
        # 反向可达：每个节点都应该能走到某个结束节点
        back = _reachable(ends, radj)
        stuck = [n for n in ids if n not in back]
        if stuck:
            errors.append("存在走不到结束节点的节点：" + "、".join(stuck[:8]))
    # 判断节点的出边应有守卫/标签；没有标签只提示，不强杀
    for n in ids:
        if kinds[n] == "decision":
            labels = [_text(raw.get("label")) for a, b, raw in es if a == n and b in idset]
            if any(not x for x in labels):
                warnings.append(f"判断节点有出边没写条件：{n}")
    return errors, warnings


def validate_usecase(data):
    errors, warnings = [], []
    raw_actors = data.get("actors") or data.get("participants") or []
    raw_cases = data.get("usecases") or data.get("cases") or data.get("nodes") or []
    raw_rels = data.get("relations") or data.get("edges") or []
    actors = {}
    cases = {}
    for i, a in enumerate(raw_actors):
        if isinstance(a, dict):
            key = _text(a.get("id") or a.get("name") or a.get("label") or f"a{i + 1}")
            label = _text(a.get("label") or a.get("name") or key)
        else:
            key = label = _text(a)
        if key:
            actors[key] = label
    for i, u in enumerate(raw_cases):
        if isinstance(u, dict):
            key = _text(u.get("id") or u.get("name") or u.get("label") or f"u{i + 1}")
            label = _text(u.get("label") or u.get("name") or key)
        else:
            key = label = _text(u)
        if key:
            cases[key] = label
    if not cases:
        return ["usecase 缺少 usecases 用例"], warnings
    idset = set(actors) | set(cases)
    assoc = {a: 0 for a in actors}
    case_rel = {u: 0 for u in cases}
    include_edges = []
    seen = set()
    for raw in raw_rels:
        if not isinstance(raw, dict):
            continue
        a, b = raw.get("from"), raw.get("to")
        if a is None or b is None:
            errors.append("存在缺少 from/to 的用例关系")
            continue
        a, b = _text(a), _text(b)
        if a not in idset or b not in idset:
            errors.append(f"关系端点不存在：{a} → {b}")
            continue
        kind = _text(
            raw.get("type") or raw.get("kind") or raw.get("label") or "association"
        ).lower()
        if "include" in kind or "包含" in kind:
            kind = "include"
        elif "extend" in kind or "扩展" in kind:
            kind = "extend"
        elif "general" in kind or "泛化" in kind:
            kind = "generalization"
        else:
            kind = "association"
        if (a, b, kind) in seen:
            errors.append(f"重复关系：{a} → {b} ({kind})")
        seen.add((a, b, kind))
        if kind == "association":
            if a in actors and b in cases:
                assoc[a] += 1
                case_rel[b] += 1
            elif b in actors and a in cases:
                assoc[b] += 1
                case_rel[a] += 1
            else:
                errors.append(f"关联关系必须连接参与者和用例：{a} → {b}")
        elif kind in ("include", "extend"):
            if a not in cases or b not in cases:
                errors.append(f"{kind} 两端必须都是用例：{a} → {b}")
            else:
                case_rel[a] += 1
                case_rel[b] += 1
                if kind == "include":
                    include_edges.append((a, b))
        elif kind == "generalization":
            if (a in actors) != (b in actors):
                errors.append(f"泛化两端类型必须一致：{a} → {b}")
            elif a in cases and b in cases:
                # 用例之间的泛化也是图上的一条有效关系，不能算孤立用例
                case_rel[a] += 1
                case_rel[b] += 1
    assoc_actor_count = {}
    for a, b, kind in seen:
        if kind != "association":
            continue
        if a in actors and b in cases:
            assoc_actor_count[b] = assoc_actor_count.get(b, 0) + 1
        elif b in actors and a in cases:
            assoc_actor_count[a] = assoc_actor_count.get(a, 0) + 1
    inc_srcs = {}
    for a, b, kind in seen:
        if kind in ("include", "extend") and a in cases and b in cases:
            inc_srcs.setdefault(b, []).append(a)
    for u in cases:
        n_inc = len(inc_srcs.get(u, []))
        n_actor = assoc_actor_count.get(u, 0)
        if n_inc and n_actor:
            msg = (
                f"用例「{u}」被 {n_actor} 个参与者直接关联，又被 {n_inc} 个用例 include/扩展："
                "参与者应关联发起用例，公共行为不要同时直连参与者并被大量 include。"
            )
            if n_inc >= 3 or n_actor >= 3:
                errors.append(msg)
            else:
                warnings.append(msg)
    for a in actors:
        if assoc[a] == 0:
            errors.append(f"参与者没有关联任何用例：{a}")
    for u in cases:
        if case_rel[u] == 0:
            errors.append(f"用例没有关联/包含/扩展/泛化关系：{u}")
    if include_edges and _cycle(list(cases), include_edges):
        errors.append("include 关系存在环")
    if not data.get("system") and not data.get("system_name"):
        warnings.append("没有给 system 系统边界名")
    return errors, warnings


def validate_vopc(data):
    errors, warnings = [], []
    if _text(data.get("style")).lower() == "details":
        return errors, warnings
    nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict)]
    edges = data.get("edges") or []
    if not nodes:
        return ["VOPC 缺少 nodes"], warnings
    ids, idset, es = _graph(nodes, edges)
    for a, b, raw in es:
        if a is None or b is None or a not in idset or b not in idset:
            errors.append(f"VOPC 连线端点不存在：{a} → {b}")
    kinds = {_text(n.get("id") or n.get("name")): _text(n.get("kind")).lower() for n in nodes}
    if "boundary" not in kinds.values() and "边界类" not in kinds.values():
        errors.append("VOPC 至少需要一个 boundary 边界类")
    if "control" not in kinds.values() and "控制类" not in kinds.values():
        errors.append("VOPC 至少需要一个 control 控制类")
    if "entity" not in kinds.values() and "实体类" not in kinds.values():
        errors.append("VOPC 至少需要一个 entity 实体类")
    return errors, warnings


def _pert_parts(data):
    """把 PERT data 拆成 (声明的节点, 活动列表, 解析错误)。"""
    declared = []
    for i, n in enumerate(data.get("nodes") or []):
        nid = _text(n.get("id") if isinstance(n, dict) else n)
        if nid:
            declared.append(nid)
    acts, errors = [], []
    for i, a in enumerate(data.get("activities") or data.get("edges") or []):
        if not isinstance(a, dict):
            errors.append(f"第 {i + 1} 条活动不是对象")
            continue
        frm = a.get("from", a.get("source", a.get("start")))
        to = a.get("to", a.get("target", a.get("end")))
        name = _text(a.get("name") or a.get("label"))
        dur_raw = a.get("duration", a.get("time"))
        try:
            duration = float(dur_raw)
        except (TypeError, ValueError):
            errors.append(f"活动「{name or i + 1}」的工期不是数字：{dur_raw!r}")
            continue
        if duration < 0:
            errors.append(f"活动「{name or i + 1}」的工期不能为负：{dur_raw!r}")
            continue
        acts.append({"name": name, "from": _text(frm), "to": _text(to), "duration": duration})
    return declared, acts, errors


def _pert_times(nodes, acts):
    """正推 ES/EF、逆推 LS/LF，返回 {活动下标: (es, ls, tf)} 和总工期；有环返回 (None, 0)。"""
    succ = {n: [] for n in nodes}
    indeg = {n: 0 for n in nodes}
    for i, a in enumerate(acts):
        succ[a["from"]].append((a["to"], i))
        indeg[a["to"]] += 1
    queue = [n for n in nodes if indeg[n] == 0]
    topo = []
    while queue:
        u = queue.pop(0)
        topo.append(u)
        for v, _ in succ[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    if len(topo) != len(nodes):
        return None, 0
    E = {n: 0.0 for n in nodes}
    for u in topo:
        for v, i in succ[u]:
            E[v] = max(E[v], E[u] + acts[i]["duration"])
    total = max(E.values()) if E else 0
    L = {n: total for n in nodes}
    for u in reversed(topo):
        if succ[u]:
            L[u] = min(L[v] - acts[i]["duration"] for v, i in succ[u])
    out = {}
    for i, a in enumerate(acts):
        es = E[a["from"]]
        ls = L[a["to"]] - a["duration"]
        out[i] = (es, ls, ls - es)
    return out, total


def validate_pert(data):
    """PERT / 双代号（AOA）网络图的通用校验。

    规则来自双代号网络图的通用画法（不针对某道题）：
    - 同一对节点之间只能有一条活动，多条要用虚活动拆开（虚活动工期 0）
    - 唯一源点、唯一汇点；无环；所有节点从源点可达、能到汇点
    - 可选 dependencies 给出任务表时，校验 AOA 反推的直接前驱与工期是否精确一致
    - 可选 critical_path 给出时，校验这些活动确实总时差为 0、且工期之和等于总工期
    """
    errors, warnings = [], []
    declared, acts, parse_errors = _pert_parts(data)
    errors.extend(parse_errors)
    if not acts:
        errors.append("PERT 需要 activities：每个活动给 name / from / to / duration")
        return errors, warnings
    for a in acts:
        label = a["name"] or f"{a['from']}→{a['to']}"
        if not a["from"] or not a["to"]:
            errors.append(f"活动「{label}」缺少起点或终点节点")
        elif a["from"] == a["to"]:
            errors.append(f"活动「{label}」的起点和终点不能是同一个节点")
    if errors:
        return errors, warnings
    nodes = []
    for nid in declared:
        if nid not in nodes:
            nodes.append(nid)
    for a in acts:
        for nid in (a["from"], a["to"]):
            if nid not in nodes:
                nodes.append(nid)
    if declared:
        bad = [
            a["name"] or f"{a['from']}→{a['to']}"
            for a in acts
            if a["from"] not in declared or a["to"] not in declared
        ]
        if bad:
            errors.append("这些活动的端点不在 nodes 里：" + "、".join(bad[:6]))
    pairs = {}
    for a in acts:
        key = (a["from"], a["to"])
        pairs.setdefault(key, []).append(a["name"] or "虚活动")
    for (u, v), names in pairs.items():
        if len(names) > 1:
            errors.append(
                f"节点 {u}→{v} 之间有 {len(names)} 条活动（{'、'.join(names)}）："
                "双代号网络里同一对节点之间只能有一条活动，多条请插入虚活动（工期 0）拆开"
            )
    indeg = {n: 0 for n in nodes}
    outdeg = {n: 0 for n in nodes}
    adj = {n: [] for n in nodes}
    for a in acts:
        indeg[a["to"]] += 1
        outdeg[a["from"]] += 1
        adj[a["from"]].append(a["to"])
    sources = [n for n in nodes if indeg[n] == 0]
    sinks = [n for n in nodes if outdeg[n] == 0]
    if len(sources) != 1:
        errors.append(
            "PERT 必须有唯一源点（无入边的节点），现在有：" + ("、".join(sources) or "无")
        )
    if len(sinks) != 1:
        errors.append("PERT 必须有唯一汇点（无出边的节点），现在有：" + ("、".join(sinks) or "无"))
    if len(sources) == 1:
        reached = _reachable(sources, adj)
        unreachable = [n for n in nodes if n not in reached]
        if unreachable:
            errors.append("这些节点从源点不可达：" + "、".join(unreachable[:8]))
    if len(sinks) == 1:
        radj = {n: [] for n in nodes}
        for a in acts:
            radj[a["to"]].append(a["from"])
        can_reach = _reachable(sinks, radj)
        dead = [n for n in nodes if n not in can_reach]
        if dead:
            errors.append("这些节点到不了汇点：" + "、".join(dead[:8]))
    times, total = _pert_times(nodes, acts)
    if times is None:
        errors.append("PERT 网络存在环（活动依赖成环），请检查 from/to")
        return errors, warnings
    # 工期 0 的活动是虚活动（只传递依赖，不是真实任务）。依赖校验要"虚活动透明"：
    # 不能把 d1 这种虚活动名当成真实紧前任务去和任务表比。
    named = [a for a in acts if a["name"]]
    real = [a for a in named if a["duration"] > 1e-9]
    dummies = [a for a in acts if a["duration"] <= 1e-9]
    dummy_edges = [(a["from"], a["to"]) for a in dummies]
    dummy_names = {a["name"] for a in dummies if a["name"]}
    names = [a["name"] for a in real]
    dup_names = sorted(
        {n for n in [a["name"] for a in named] if [x["name"] for x in named].count(n) > 1}
    )
    if dup_names:
        errors.append("活动名重复：" + "、".join(dup_names[:6]))
    by_name = {a["name"]: (i, a) for i, a in enumerate(acts) if a["name"]}

    def _implied_preds(start_node):
        """反推直接前驱：真实活动 + 只穿过虚活动（工期 0）的传递依赖。"""
        nodes = {start_node}
        changed = True
        while changed:
            changed = False
            for u, v in dummy_edges:
                if v in nodes and u not in nodes:
                    nodes.add(u)
                    changed = True
        return {a["name"] for a in real if a["to"] in nodes}

    deps = data.get("dependencies") or data.get("tasks") or []
    if deps:
        dep_map = {}
        for i, row in enumerate(deps):
            if not isinstance(row, dict):
                errors.append(f"dependencies[{i}] 不是对象")
                continue
            task = _text(row.get("task") or row.get("name"))
            preds = [
                _text(x) for x in (row.get("preds") or row.get("predecessors") or []) if _text(x)
            ]
            dur_raw = row.get("duration", row.get("time"))
            try:
                dur = float(dur_raw)
            except (TypeError, ValueError):
                errors.append(f"任务「{task}」的 duration 不是数字：{dur_raw!r}")
                continue
            if not task:
                errors.append(f"dependencies[{i}] 缺少 task")
                continue
            dep_map[task] = (set(preds), dur)
        # 任务表里登记虚活动也允许（有些模型会顺手写进来），比较时忽略虚活动名
        dep_tasks = set(dep_map) - dummy_names
        missing = sorted(dep_tasks - set(names))
        extra = sorted(set(names) - dep_tasks)
        if missing:
            errors.append("dependencies 里这些任务在 AOA 中找不到：" + "、".join(missing[:8]))
        if extra:
            errors.append(
                "AOA 里这些任务没有写进 dependencies："
                + "、".join(extra[:8])
                + ("（工期 0 的虚活动不用写进任务表）" if dummy_names else "")
            )
        for name in sorted(dep_tasks & set(names)):
            idx, act = by_name[name]
            eps = _implied_preds(act["from"])
            want_preds, want_dur = dep_map[name]
            if eps != want_preds:
                errors.append(
                    f"任务「{name}」的依赖不一致："
                    f"AOA 反推直接前驱（已按虚活动穿透）{sorted(eps)}，"
                    f"任务表写 {sorted(want_preds)}"
                )
            if abs(act["duration"] - want_dur) > 1e-9:
                errors.append(
                    f"任务「{name}」工期不一致：AOA {act['duration']:g}，任务表 {want_dur:g}"
                )
    else:
        warnings.append(
            "没有给 dependencies（task/preds/duration）：只能做双代号结构校验，"
            "无法校验 AOA 是否精确表达任务依赖；建议带上任务表再调用一次"
        )
    declared_critical = data.get("critical_path") or data.get("critical") or []
    if declared_critical:
        for name in declared_critical:
            name = _text(name)
            if name not in by_name:
                errors.append(f"critical_path 里的「{name}」不是活动名")
                continue
            idx, act = by_name[name]
            tf = times[idx][2]
            if tf > 1e-9:
                errors.append(
                    f"critical_path 里的「{name}」不是关键活动（总时差 {tf:g}）；"
                    f"按当前网络计算的关键活动是："
                    + "、".join(
                        a["name"] for i2, a in enumerate(acts) if a["name"] and times[i2][2] <= 1e-9
                    )
                )
        # critical_path 在本工具里是“要标红的关键活动集合”，可以同时包含多条关键路径，
        # 所以不要求工期之和等于总工期；只校验列进来的活动确实都是关键活动。
    return errors, warnings


_SEQ_KINDS = {
    "actor",
    "boundary",
    "control",
    "entity",
    "参与者",
    "边界类",
    "控制类",
    "实体类",
    "边界",
    "控制",
    "实体",
}


def _seq_aliases(item):
    return {
        _text(item.get("id")),
        _text(item.get("name")),
        _text(item.get("label")),
    } - {""}


def validate_sequence(data):
    """时序图（顺序图）的通用校验：参与者、消息端点、激活条下标。

    只做结构/引用校验（图上能画出来且不悬空），不判断业务语义。
    """
    errors, warnings = [], []
    raw = data.get("actors") or data.get("participants") or []
    if not isinstance(raw, list) or not raw:
        return ["sequence 至少需要 2 个参与者（actors），每个给 id/label/kind"], []
    if len(raw) < 2:
        warnings.append("sequence 只有 1 个参与者，通常至少 2 个（参与者 + 对象）")
    keys, aliases = [], set()
    for i, a in enumerate(raw):
        if not isinstance(a, dict):
            errors.append(f"第 {i + 1} 个参与者必须是对象（给 id/label/kind），不要传字符串：{a!r}")
            continue
        label = _text(a.get("label") or a.get("name") or a.get("id") or f"actor{i + 1}")
        key = _text(a.get("id") or a.get("name") or label)
        if key in keys:
            errors.append(f"参与者 id 重复：{key}")
        keys.append(key)
        aliases |= _seq_aliases(a)
        kind = _text(a.get("kind") or a.get("stereotype")).lower()
        if not kind and a.get("is_actor") is True:
            kind = "actor"
        if not kind:
            errors.append(
                f"参与者「{label}」缺少 kind：人/角色写 actor，"
                "界面/控制/实体写 boundary|control|entity"
            )
        elif kind not in _SEQ_KINDS:
            errors.append(
                f"参与者「{label}」的 kind={kind!r} 不认识：只能是 actor/boundary/control/entity"
            )
    messages = data.get("messages") or []
    if not isinstance(messages, list):
        errors.append("messages 必须是数组")
        messages = []
    if not messages and not errors:
        warnings.append("messages 是空的：时序图没有任何消息")
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            errors.append(f"第 {i + 1} 条消息必须是对象（含 from/to/text）")
            continue
        frm, to = _text(m.get("from")), _text(m.get("to"))
        if not frm or not to:
            errors.append(f"第 {i + 1} 条消息缺少 from 或 to（消息必须连到两个参与者）")
            continue
        for role, ref in (("from", frm), ("to", to)):
            if ref not in aliases:
                errors.append(
                    f"第 {i + 1} 条消息的 {role}={ref!r} 不是 actors 里的参与者"
                    "（端点写 id / label / name 之一，不能随手造名字）"
                )
        if not _text(m.get("text") or m.get("label") or m.get("message")):
            warnings.append(f"第 {i + 1} 条消息没有文字（text），图上会是一条空箭头")
    activations = data.get("activations") or []
    if isinstance(activations, list):
        for i, a in enumerate(activations):
            if not isinstance(a, dict):
                errors.append(f"activations[{i}] 必须是对象（actor/from/to）")
                continue
            actor = _text(a.get("actor"))
            if actor and actor not in aliases:
                errors.append(f"activations[{i}] 的 actor={actor!r} 不是 actors 里的参与者")
            for k in ("from", "to"):
                try:
                    idx = int(a.get(k))
                except (TypeError, ValueError):
                    errors.append(f"activations[{i}].{k} 必须是 messages 的下标（整数）")
                    continue
                if idx < 0 or idx >= len(messages):
                    errors.append(
                        f"activations[{i}].{k}={idx} 超出 messages 下标范围 0..{len(messages) - 1}"
                    )
    return errors, warnings


def validate_diagram(kind, data):
    key = _text(kind).lower()
    if key in ("pert", "网络图", "双代号", "双代号网络图", "网络计划图"):
        return validate_pert(data)
    if key in ("sequence", "时序图", "顺序图", "sequence diagram"):
        return validate_sequence(data)
    if key in ("activity", "swimlane"):
        return validate_activity(data)
    if key in ("usecase", "use-case"):
        return validate_usecase(data)
    if key == "vopc":
        return validate_vopc(data)
    return [], []
