"""diagram_model：四类 UML 图的轻量编译器。

kind:
  usecase   参与者/用例/关系
  sequence  参与者/消息/步骤/回传
  structure 边界/控制/实体类与关系
  activity  泳道/节点/判断/连线

输出：规范化 diagram、Python diagnostics、C 结构校验结果。
C 只做结构和顺序断言；原题覆盖仍由 Python 的 source_clauses/coverage 做。
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

from .. import diagram_execution
from . import source_guard, usecase_review


@dataclass
class Diagnostic:
    code: str
    severity: str
    message: str


@dataclass
class Model:
    kind: str = ""
    goal: str = ""
    nodes: list = field(default_factory=list)
    edges: list = field(default_factory=list)
    diagram: dict = field(default_factory=dict)
    diagnostics: list = field(default_factory=list)

    def error(self, code, msg):
        self.diagnostics.append(Diagnostic(code, "error", msg))

    def warn(self, code, msg):
        self.diagnostics.append(Diagnostic(code, "warning", msg))


def _dbg(text):
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _run_c_generic(code):
    """编译并运行 C 结构断言。

    部署显式打开隔离后只走 ``deck/diagram_execution.py``（服务端生成的 C 字符串 +
    固定编译选项，受限临时单元里编译执行，不复制用户工作区、无技能挂载、不回写）。
    适配器自己 fail closed，这里**绝不回退宿主 gcc**；关闭开关时保留旧开发行为。
    """
    if diagram_execution.isolation_enabled():
        return diagram_execution.run_c_check(code, mode="diagram")
    gcc = shutil.which("gcc")
    if not gcc:
        return {"ok": True, "skipped": True, "reason": "gcc 不可用"}
    try:
        with tempfile.TemporaryDirectory(prefix="diagram-c-") as tmp:
            src = os.path.join(tmp, "m.c")
            exe = os.path.join(tmp, "m")
            with open(src, "w", encoding="utf-8") as f:
                f.write(code)
            cp = subprocess.run(
                [gcc, "-std=c11", "-Wall", "-Wextra", "-O0", src, "-o", exe],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if cp.returncode != 0:
                return {
                    "ok": False,
                    "compiled": False,
                    "error": (cp.stderr or cp.stdout or "gcc failed")[-1800:],
                }
            rp = subprocess.run([exe], capture_output=True, text=True, timeout=5)
            return {
                "ok": rp.returncode == 0,
                "compiled": True,
                "run_code": rp.returncode,
                "stdout": (rp.stdout or "")[-1000:],
                "stderr": (rp.stderr or "")[-2000:],
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "compiled": False, "error": str(exc)}


def _c_node(kind, name):
    return f"  {{ {kind}, {_dbg(name)} }}"


def _c_edge(etype, a, b, extra=""):
    return f"  {{ {etype}, {a}, {b}{extra} }}"


def _coverage(spec, valid_targets):
    diagnostics = []
    clauses = [str(x).strip() for x in (spec.get("source_clauses") or []) if str(x).strip()]
    raw = spec.get("coverage") or []
    if not clauses:
        return diagnostics, 0
    if isinstance(raw, dict):
        raw = [{"clause": k, "targets": v if isinstance(v, list) else [v]} for k, v in raw.items()]
    if raw and all(isinstance(x, str) for x in raw):
        msg = (
            "coverage 格式不对：不能是字符串数组。请写成 "
            '[{"clause":"原题短句","targets":["节点id"]}]，'
            '或 {"原题短句": ["节点id"]}'
        )
        return [Diagnostic("COV000", "error", msg)], 0
    pairs = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        src = c.get("source")
        if src is None:
            src = c.get("clause")
        if src is None:
            src = c.get("source_clause")
        if src is None:
            src = c.get("text")
        if isinstance(src, int) and 0 <= src < len(clauses):
            src = clauses[src]
        targets = c.get("targets") or c.get("nodes") or c.get("covered_by") or c.get("target")
        if isinstance(targets, (str, int)):
            targets = [targets]
        if not isinstance(targets, list):
            targets = []
        pairs.append((str(src or ""), [str(t) for t in targets if str(t).strip()]))
    mapped = 0
    for clause in clauses:
        hit = False
        for src, targets in pairs:
            if src and (src in clause or clause in src):
                hit = True
                if not targets:
                    diagnostics.append(
                        Diagnostic("COV001", "error", f"原题句子没有映射目标：{clause[:50]}")
                    )
                for t in targets:
                    if valid_targets and t not in valid_targets and t not in ("exempt", "豁免"):
                        diagnostics.append(Diagnostic("COV002", "error", f"覆盖目标不存在：{t}"))
                break
        if hit:
            mapped += 1
        else:
            diagnostics.append(Diagnostic("COV003", "error", f"原题句子没有被覆盖：{clause[:60]}"))
    return diagnostics, mapped


def _usecase(spec):
    from . import usecase_model

    raw = json.loads(usecase_model.compile_usecase(spec))
    if "error" in raw:
        return raw
    raw["kind"] = "usecase"
    # 独立粒度审稿塞在编译内部：不增加外层工具调用。
    # 默认开启；显式 granularity_review=false 可关闭。
    if raw.get("ok") and spec.get("granularity_review", True) is not False:
        review = usecase_review.review_usecase_granularity(spec, raw)
        raw["granularity_review"] = review
        raw.setdefault("diagnostics", []).extend(review.get("diagnostics") or [])
        if any(d.get("severity") == "error" for d in (review.get("diagnostics") or [])):
            raw["ok"] = False
    return raw


_SEQ_KIND_ALIASES = {
    "actor": "actor",
    "参与者": "actor",
    "参与者（人）": "actor",
    "person": "actor",
    "human": "actor",
    "小人": "actor",
    "boundary": "boundary",
    "边界类": "boundary",
    "边界": "boundary",
    "control": "control",
    "控制类": "control",
    "控制": "control",
    "entity": "entity",
    "实体类": "entity",
    "实体": "entity",
}


def _seq_kind(value, is_actor=False):
    """把参与者 kind 归一到 actor / boundary / control / entity。

    旧 spec 没写 kind 时仍按 actor（小人）处理，保持兼容；写了但不认识的
    返回空串，由调用方报错——不要静默画成小人（BCE 时序图会全变小人）。
    """
    raw = str(value or "").strip().lower()
    if not raw and is_actor:
        return "actor"
    return _SEQ_KIND_ALIASES.get(raw, "")


def _sequence(spec):
    m = Model(kind="sequence", goal=str(spec.get("goal") or ""))
    raw_actors = spec.get("participants") or spec.get("actors") or []
    raw_msgs = spec.get("messages") or []
    ids = {}
    for i, a in enumerate(raw_actors):
        if isinstance(a, str):
            a = {"id": a, "label": a}
        if not isinstance(a, dict):
            m.error("SEQ001", f"participants[{i}] 不是对象")
            continue
        aid = str(a.get("id") or a.get("label") or "").strip()
        label = str(a.get("label") or a.get("name") or aid)
        raw_kind = a.get("kind") or a.get("stereotype") or ""
        kind = _seq_kind(raw_kind, a.get("is_actor") is True)
        if not kind:
            if str(raw_kind or "").strip():
                m.error(
                    "SEQ010",
                    f"participants[{i}] 的 kind={raw_kind!r} 不认识："
                    "actor/boundary/control/entity（也接受 参与者/边界类/控制类/实体类）",
                )
                continue
            kind = "actor"  # 兼容旧 spec：没写 kind 的参与者仍按小人画
        if not aid:
            m.error("SEQ001", f"participants[{i}] 缺少 id")
            continue
        if aid in ids:
            m.error("SEQ002", f"participant 重复：{aid}")
            continue
        ids[aid] = {"id": aid, "label": label, "kind": kind}
    if not ids:
        m.error("SEQ003", "participants 不能为空")

    msgs = []
    aliases = {k: k for k in ids}
    for v in ids.values():
        aliases[v["label"]] = v["id"]
    for i, raw in enumerate(raw_msgs):
        if not isinstance(raw, dict):
            m.error("SEQ004", f"messages[{i}] 不是对象")
            continue
        frm = aliases.get(str(raw.get("from") or ""))
        to = aliases.get(str(raw.get("to") or ""))
        text = str(raw.get("text") or raw.get("label") or "").strip()
        if not frm or not to:
            m.error("SEQ005", f"message {i} 端点不存在：{raw.get('from')} -> {raw.get('to')}")
            continue
        typ = str(raw.get("type") or "call").lower()
        step = raw.get("step")
        try:
            step = int(step) if step is not None else i + 1
        except (TypeError, ValueError):
            step = i + 1
        reply = raw.get("reply_to")
        try:
            reply = int(reply) if reply is not None else None
        except (TypeError, ValueError):
            reply = None
        if reply is not None:
            # 允许 reply_to 写 step 号，自动映射到前面的 message 下标
            for idx, prev in enumerate(msgs):
                if prev.get("step") == reply and prev.get("type") in ("call", "async", "sync"):
                    reply = idx
                    break
        msgs.append(
            {
                "from": frm,
                "to": to,
                "text": text,
                "type": typ,
                "step": step,
                "reply_to": reply,
                "dashed": typ in ("return", "reply"),
            }
        )
    if not msgs:
        m.error("SEQ006", "messages 不能为空")
    used = set()
    last_step = 0
    for i, msg in enumerate(msgs):
        used.add(msg["from"])
        used.add(msg["to"])
        if msg["step"] <= last_step:
            m.error("SEQ007", f"message {i} 的 step 没有递增")
        last_step = max(last_step, msg["step"])
        if msg["type"] in ("return", "reply"):
            r = msg["reply_to"]
            if r is None or r < 0 or r >= i or msgs[r]["type"] not in ("call", "async", "sync"):
                m.error("SEQ008", f"message {i} 的 return 没有对应的 call/reply_to")
    for pid in ids:
        if pid not in used:
            m.error("SEQ009", f"participant {pid} 没有任何消息")
    targets = set(ids) | {f"message:{i}" for i in range(len(msgs))}
    cov, mapped = _coverage(spec, targets)
    m.diagnostics += cov
    m.nodes = [{"id": k, "label": v["label"], "kind": v["kind"]} for k, v in ids.items()]
    m.edges = [{"from": x["from"], "to": x["to"], "text": x["text"]} for x in msgs]
    m.diagram = {
        "actors": m.nodes,
        "messages": [
            {"from": x["from"], "to": x["to"], "text": x["text"], "dashed": x["dashed"]}
            for x in msgs
        ],
    }
    m._msgs = msgs  # type: ignore[attr-defined]
    m._coverage_count = mapped  # type: ignore[attr-defined]
    return m


def _structure(spec):
    m = Model(kind="structure", goal=str(spec.get("goal") or ""))
    raw_nodes = spec.get("classes") or spec.get("nodes") or []
    raw_rels = spec.get("relations") or spec.get("edges") or []
    nodes = []
    ids = set()
    kinds = {
        "boundary": "boundary",
        "边界": "boundary",
        "边界类": "boundary",
        "control": "control",
        "控制": "control",
        "控制类": "control",
        "entity": "entity",
        "实体": "entity",
        "实体类": "entity",
    }
    for i, n in enumerate(raw_nodes):
        if not isinstance(n, dict):
            m.error("STR001", f"classes[{i}] 不是对象")
            continue
        nid = str(n.get("id") or n.get("label") or "").strip()
        if not nid:
            m.error("STR001", f"classes[{i}] 缺少 id")
            continue
        if nid in ids:
            m.error("STR002", f"class id 重复：{nid}")
            continue
        kind = kinds.get(str(n.get("kind") or "").strip().lower())
        if not kind:
            m.error("STR003", f"class {nid} kind 必须是 boundary/control/entity")
            continue
        ids.add(nid)
        nodes.append(
            {
                "id": nid,
                "label": str(n.get("label") or nid),
                "kind": kind,
                "attributes": n.get("attributes") or [],
                "operations": n.get("operations") or [],
            }
        )
    rels = []
    deg = {n["id"]: 0 for n in nodes}
    for i, r in enumerate(raw_rels):
        if not isinstance(r, dict):
            m.error("STR004", f"relations[{i}] 不是对象")
            continue
        a, b = str(r.get("from") or ""), str(r.get("to") or "")
        if a not in ids or b not in ids:
            m.error("STR005", f"relation 端点不存在：{a} -> {b}")
            continue
        if a == b:
            m.error("STR006", f"relation 不能自指：{a}")
            continue
        rels.append({"type": str(r.get("type") or "association"), "from": a, "to": b})
        deg[a] += 1
        deg[b] += 1
    for nid, d in deg.items():
        if d == 0:
            m.error("STR007", f"class {nid} 没有任何关系")
    targets = ids
    cov, mapped = _coverage(spec, targets)
    m.diagnostics += cov
    m.nodes = nodes
    m.edges = rels
    m.diagram = {
        "nodes": [
            {
                "id": n["id"],
                "label": n["label"],
                "kind": n["kind"],
                "attributes": n["attributes"],
                "operations": n["operations"],
            }
            for n in nodes
        ],
        "edges": rels,
    }
    m._coverage_count = mapped  # type: ignore[attr-defined]
    return m


def _activity(spec):
    m = Model(kind="activity", goal=str(spec.get("goal") or ""))
    raw_nodes = spec.get("nodes") or []
    raw_edges = spec.get("edges") or []
    nodes = []
    ids = set()
    decision_kinds = {"decision", "判断", "条件"}
    for i, n in enumerate(raw_nodes):
        if not isinstance(n, dict):
            m.error("ACT001", f"nodes[{i}] 不是对象")
            continue
        nid = str(n.get("id") or "").strip()
        if not nid:
            m.error("ACT001", f"nodes[{i}] 缺少 id")
            continue
        if nid in ids:
            m.error("ACT002", f"node id 重复：{nid}")
            continue
        kind = str(n.get("kind") or "action").lower()
        ids.add(nid)
        nodes.append(
            {"id": nid, "label": str(n.get("label") or ""), "kind": kind, "lane": n.get("lane")}
        )
    edges = []
    out = {n["id"]: 0 for n in nodes}
    for i, e in enumerate(raw_edges):
        if not isinstance(e, dict):
            m.error("ACT003", f"edges[{i}] 不是对象")
            continue
        a, b = str(e.get("from") or ""), str(e.get("to") or "")
        if a not in ids or b not in ids:
            m.error("ACT004", f"edge 端点不存在：{a} -> {b}")
            continue
        edges.append({"from": a, "to": b, "label": str(e.get("label") or "")})
        out[a] += 1
    for n in nodes:
        if n["kind"] in decision_kinds and out[n["id"]] < 2:
            m.error("ACT005", f"判断节点 {n['id']} 至少要有两条出边")
        if n["kind"] in decision_kinds and out[n["id"]] >= 2:
            labels = [e["label"] for e in edges if e["from"] == n["id"]]
            if any(not x.strip() for x in labels):
                m.error("ACT006", f"判断节点 {n['id']} 有出边缺少条件标签")
    # 判断表统一放在 spec.decisions；有 decision 节点就必须有表
    decision_nodes = [n["id"] for n in nodes if n["kind"] in decision_kinds]
    tables = spec.get("decisions") or []
    if decision_nodes:
        if not isinstance(tables, list) or not tables:
            m.error("ACT009", "活动图含判断节点，必须在 spec.decisions 写判断表")
        by_id = {}
        for d in tables:
            if not isinstance(d, dict):
                m.error("ACT010", "decisions 里的项必须是对象")
                continue
            did = str(d.get("id") or "").strip()
            branches = d.get("branches")
            if not did or not d.get("question"):
                m.error("ACT010", "每个判断需要 id 和 question")
                continue
            if did in by_id:
                m.error("ACT010", f"判断 id 重复：{did}")
                continue
            out_targets = [e["to"] for e in edges if e["from"] == did]
            if (
                isinstance(branches, list)
                and branches
                and all(isinstance(x, str) for x in branches)
            ):
                if len(branches) == len(out_targets):
                    branches = [
                        {"condition": x, "next": out_targets[i]} for i, x in enumerate(branches)
                    ]
            if not isinstance(branches, list) or len(branches) < 2:
                m.error("ACT011", f"判断 {did} 至少要有两个分支")
                continue
            for b in branches:
                if not isinstance(b, dict):
                    m.error("ACT011", f"判断 {did} 的分支需要对象")
                    continue
                cond = str(b.get("condition") or b.get("label") or b.get("name") or "").strip()
                nxt = str(b.get("next") or b.get("to") or b.get("target") or "").strip()
                if not cond or not nxt:
                    m.error("ACT011", f"判断 {did} 的分支需要 condition 和 next（或 to）")
                    continue
                if nxt not in ids and nxt.lower() not in ("end", "结束", "终止", "e", "final"):
                    m.error("ACT011", f"判断 {did} 的分支目标不存在：{nxt}")
            by_id[did] = d
        for did in decision_nodes:
            if did not in by_id:
                m.error("ACT009", f"判断节点 {did} 没有写进 spec.decisions")
        for did in by_id:
            if did not in ids:
                m.error("ACT010", f"判断表里的 {did} 在图中没有对应节点")
    if not any(n["kind"] in ("start", "初始") for n in nodes):
        m.error("ACT007", "活动图缺少 start 节点")
    if not any(n["kind"] in ("end", "结束", "终止") for n in nodes):
        m.error("ACT008", "活动图缺少 end 节点")
    targets = ids
    cov, mapped = _coverage(spec, targets)
    m.diagnostics += cov
    m.nodes = nodes
    m.edges = edges
    m.diagram = {"lanes": spec.get("lanes") or [], "nodes": nodes, "edges": edges}
    m._coverage_count = mapped  # type: ignore[attr-defined]
    return m


def _c_check_text(m, c_check):
    """把普通图 C 校验的 stderr 翻译成中文说明。"""
    raw = str(c_check.get("error") or c_check.get("stderr") or "").strip()
    ids = [str(n.get("id")) for n in getattr(m, "nodes", [])]
    names, others = [], []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("C_ORPHAN"):
            try:
                idx = int(line.split()[1])
            except (IndexError, ValueError):
                others.append(line)
                continue
            names.append(ids[idx] if 0 <= idx < len(ids) else "#%d" % idx)
        else:
            others.append(line)
    parts = []
    if names:
        parts.append(
            "图里有这些节点没有任何连线（孤立节点）："
            + "、".join("「%s」" % x for x in names)
            + "。修法：补上连线，或删掉多余节点。"
        )
    if others:
        parts.append("其它 C 校验信息：" + "；".join(others)[:400])
    return "；".join(parts) if parts else raw[:300]


def compile_diagram(kind, spec):
    kind = str(kind or "").strip().lower()
    if kind in ("swimlane", "带泳道活动图", "活动图"):
        kind = "activity"
    if kind not in ("usecase", "sequence", "structure", "activity"):
        return {"error": "kind 只能是 usecase / sequence / structure / activity"}
    if not isinstance(spec, dict):
        return {"error": "spec 必须是对象"}
    spec = dict(spec)
    if kind == "usecase":
        # 用例模型有自己的编译器（含审稿），source 锁也在它内部两阶段处理
        return _usecase(spec)
    auto = (
        "auto:"
        + hashlib.sha1((kind + "|" + str(spec.get("goal") or "")).encode("utf-8")).hexdigest()[:12]
    )
    parsed_source_id = spec.get("source_id") or auto
    # 第一段：只读校验，不落库；编译通过后才 commit
    effective, source_diags = source_guard.peek(parsed_source_id, spec.get("source_clauses"))
    if source_diags:
        return {
            "ok": False,
            "error": source_diags[0]["message"],
            "diagnostics": source_diags,
            "kind": kind,
        }
    spec["source_clauses"] = effective
    m = (
        _sequence(spec)
        if kind == "sequence"
        else _structure(spec)
        if kind == "structure"
        else _activity(spec)
    )
    errors = [
        {"code": d.code, "severity": d.severity, "message": d.message}
        for d in m.diagnostics
        if d.severity == "error"
    ]
    warnings = [
        {"code": d.code, "severity": d.severity, "message": d.message}
        for d in m.diagnostics
        if d.severity == "warning"
    ]
    c_code = _c_source(m)
    c_check = _run_c_generic(c_code)
    if not c_check.get("ok", False):
        m.error("C001", "图结构校验失败：" + _c_check_text(m, c_check))
        errors += [
            {"code": d.code, "severity": d.severity, "message": d.message}
            for d in m.diagnostics
            if d.severity == "error" and d.code == "C001"
        ]
    ok = not any(d.severity == "error" for d in m.diagnostics)
    if ok:
        source_guard.commit(parsed_source_id, effective)
    return {
        "ok": ok,
        "kind": kind,
        "summary": {
            "nodes": len(m.nodes),
            "edges": len(m.edges),
            "coverage": getattr(m, "_coverage_count", 0),
            "errors": sum(1 for d in m.diagnostics if d.severity == "error"),
            "warnings": sum(1 for d in m.diagnostics if d.severity == "warning"),
        },
        "diagnostics": errors + warnings,
        "model": {"goal": m.goal, "nodes": m.nodes, "edges": m.edges},
        "diagram": m.diagram,
        "c_check": c_check,
    }


def _c_source(m):
    nodes = m.nodes
    edges = m.edges
    body = [
        "#include <stdio.h>",
        "#include <stddef.h>",
        "typedef struct { int kind; } Node;",
        "typedef struct { int type; int from; int to; } Edge;",
        "static const Edge EDGES[] = {"
        + ", ".join(
            f"{{{0 if e.get('type') in (None, 'association') else 1},{i},{j}}}"
            for e, (i, j) in _edge_indices(nodes, edges)
        )
        + "};",
        f"static const size_t N = {len(nodes)}, E = {len(edges)};",
        "int main(void) { int deg[128] = {0}; int failed = 0;",
        "  for (size_t i = 0; i < E; i++) { if (EDGES[i].from < 0 || EDGES[i].from >= (int)N || EDGES[i].to < 0 || EDGES[i].to >= (int)N) return 2; deg[EDGES[i].from]++; deg[EDGES[i].to]++; }",
        '  for (size_t i = 0; i < N; i++) if (deg[i] == 0) { fprintf(stderr, "C_ORPHAN %zu\\n", i); failed = 1; }',
        "  return failed ? 1 : 0; }",
    ]
    return "\n".join(body) + "\n"


def _edge_indices(nodes, edges):
    idx = {n["id"]: i for i, n in enumerate(nodes)}
    out = []
    for e in edges:
        if e["from"] in idx and e["to"] in idx:
            out.append((e, (idx[e["from"]], idx[e["to"]])))
    return out


def diagram_model(kind: str, spec: dict):
    """工具入口：编译四类图。"""
    return json.dumps(compile_diagram(kind, spec), ensure_ascii=False)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "diagram_model",
            "description": (
                "编译/校验 UML 图。kind=usecase/sequence/structure/activity。"
                "输入 spec，返回规范化 diagram、Python 诊断和 C 结构校验结果。"
                "先 ok=true，再用返回的 diagram 调 draw_diagram。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["usecase", "sequence", "structure", "activity"],
                    },
                    "spec": {
                        "type": "object",
                        "description": "必须有 goal/source_clauses/coverage；source_clauses 同一 source_id 只能追加，不能删除",
                    },
                },
                "required": ["kind", "spec"],
            },
        },
    }
]
